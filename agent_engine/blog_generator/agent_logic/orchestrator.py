"""
Orchestrator with OpenAI Agents SDK + Runner + Metrics Tracking
NOW USING CENTRALIZED LLM SERVICE
"""
from agents import set_tracing_disabled
from config import settings
from tools.mcp_tools import generate_markdown_file, fetch_category_related_articles, gist_injector, generate_blog_image, fetch_keywords_auto
from utils import prompts
from utils.seo_validator import validate_seo_content, validate_and_fix_meta_description, validate_and_fix_seo_title
from utils.file_format_mappings import FILE_FORMAT_MAPPINGS, BASE_URL
from utils.helpers import mark_topic_as_generated, prepare_context, get_productInfo, get_topic_by_index, inject_file_format_links, inject_repo_example_reference, strip_unverified_code_blocks, slugify, normalize_case_preserve_formats_in_keywords, clean_ai_generated_markdown, strip_pre_frontmatter_preamble, validate_markdown_links, capitalize_file_formats_for_title, setup_logger, generate_tags_with_llm, generate_outline_with_llm, save_blog_metadata_to_sheet, extract_blog_metadata, get_topic_from_sheet, get_next_tab, extract_product_names, get_recent_layouts, convert_sheet_row_to_file_format, update_last_processed_product, repair_code_fences, strip_snippet_markers, format_related_posts, cloud_dashboard_context, ensure_cloud_dashboard_link
from utils.layouts import select_layout, HEADING_SKIP_SENTINEL
from utils.code_source import get_code_snippet
from utils.section_editor import classify_and_apply, SectionEditError
from utils.metricsRecorder import MetricsRecorder
from utils.topic_index import append_new_post, product_family_from_category, get_recent_headings, record_headings_used
from utils.internal_linker import add_internal_links
from services.LLMservice import llm_service
import json
import os
import re

# Max number of times the blog-writer agent is asked to fix a failing SEO
# audit before the run is skipped. Each attempt is a full re-generation, so
# this is deliberately small.
MAX_SEO_REVISIONS = 2


def build_seo_revision_brief(report: dict, targets: dict) -> str:
    """
    Turn a failing SEO audit report into a targeted revision instruction block
    for the blog-writer agent. Only checks that actually failed produce
    guidance. The seoTitle check is intentionally excluded - it is soft-scored
    and the title is taken verbatim from the topics sheet, so it can never on
    its own push the score below the pass threshold.

    Returns an empty string when nothing actionable remains, in which case the
    caller should stop retrying.
    """
    details = report.get("details", {})
    primary_kw = targets.get("primary_keyword", "")
    min_kw = targets.get("target_keyword_count", 5)
    fixes = []

    kw = details.get("keyword_density", {})
    if kw.get("score", 1) == 0:
        found = re.search(r"Found (\d+)", kw.get("msg", ""))
        n = int(found.group(1)) if found else 0
        need = max(min_kw - n, 1)
        fixes.append(
            f'KEYWORD DENSITY: The exact phrase "{primary_kw}" currently appears '
            f'{n} time(s) in the body but MUST appear at least {min_kw} times. '
            f'Add {need} more occurrence(s) of the exact phrase "{primary_kw}" '
            f'(verbatim, not a paraphrase), distributed naturally - e.g. one in the '
            f'introduction, one in a middle body section, one in the conclusion, and '
            f'one inside an FAQ question or answer. Do not bold or italicize them and '
            f'do not stack them all in one section.'
        )

    sec = details.get("required_sections", {})
    if sec.get("score", 1) == 0:
        msg = sec.get("msg", "")
        if "FAQ" in msg:
            fixes.append('REQUIRED SECTION: Add a "## FAQ" section with at least 3 question/answer pairs near the end of the post.')
        if "Read More" in msg:
            fixes.append('REQUIRED SECTION: Add a "## Read More" section listing 3-5 relative links to related articles.')

    code = details.get("code_wrapper", {})
    if code.get("score", 1) == 0:
        fixes.append(
            'CODE WRAPPER: Wrap the single complete, runnable code example exactly once '
            'with "<!--[COMPLETE_CODE_SNIPPET_START]-->" on the line before the opening '
            'code fence and "<!--[COMPLETE_CODE_SNIPPET_END]-->" on the line after the '
            'closing code fence.'
        )

    wc = details.get("word_count", {})
    if wc.get("score", 1) == 0:
        m = re.search(r"Min: (\d+)", wc.get("msg", ""))
        floor = m.group(1) if m else str(targets.get("min_words", 900))
        fixes.append(
            f'WORD COUNT: The post is below the minimum. Expand the body with genuinely '
            f'useful detail (deeper code explanation, prerequisites, caveats, richer FAQ '
            f'answers) until it is at least {floor} words. Do not pad with filler.'
        )

    meta = details.get("meta_description", {})
    if meta.get("score", 1) == 0:
        fixes.append(
            'META DESCRIPTION: Rewrite the frontmatter description to be between 140 and '
            '160 characters, counting every character including spaces.'
        )

    if not fixes:
        return ""

    numbered = "\n".join(f"{i}. {f}" for i, f in enumerate(fixes, 1))
    return (
        "===============================================================================\n"
        "SEO REVISION REQUIRED - FIX THE FOLLOWING BEFORE RETURNING\n"
        "===============================================================================\n"
        "The previous draft failed the SEO audit. Produce a corrected version of the "
        "SAME post that keeps all existing structure, headings, links and code, and "
        "changes ONLY what is needed to resolve these issues:\n\n"
        f"{numbered}\n\n"
        "Return the COMPLETE corrected post (frontmatter + body). Do not add commentary."
    )

class BlogOrchestrator: 
    def __init__(self, brand="aspose.com", agent_owner="Muhammad Mustafa", run_env=None):
        """
        Initialize Blog Orchestrator
        
        Args:
            brand: Brand name (aspose.com, groupdocs.com, conholdate.com)
            agent_owner: Name of the agent owner
            run_env: Environment - "DEV" or "PROD" (auto-detected if None)
        """
        self.brand = brand.lower().strip()
        self.products = self.load_products()
        self.log = setup_logger()
        
        # Initialize metrics recorder with updated parameters
        self.metrics = MetricsRecorder(
            agent_name="Blog Post Generator",
            agent_owner=agent_owner,
            job_type="Blog Post Generation",
            run_env=run_env
        )
        
        print(f" Orchestrator initialized")
        print(f"   Run ID: {self.metrics.run_id}")
        print(f"   Environment: {self.metrics.run_env}")
        print(f"   Owner: {self.metrics.agent_owner}")

    def load_products(self):
        """Load products from correct JSON based on brand name"""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        data_dir = os.path.join(base_dir, "../../", "content/productsData")
        
        if not os.path.exists(data_dir):
            raise FileNotFoundError(f"Data directory not found: {data_dir}")
        
        filename = f"{self.brand}.json"
        products_path = os.path.join(data_dir, filename)
        
        if not os.path.exists(products_path):
            available_files = [f for f in os.listdir(data_dir) if f.endswith('.json')]
            available_brands = [f.replace('.json', '') for f in available_files]
            raise FileNotFoundError(
                f"Products file not found for brand '{self.brand}'. "
                f"Available brands: {', '.join(available_brands)}"
            )
        
        with open(products_path, "r") as f:
            return json.load(f)

    async def create_blog_autonomously(
        self, 
        author: str = "",
    ):
        """Let the agent autonomously create a blog with metrics tracking"""
        set_tracing_disabled(disabled=True)

        # ── GSC-first topic selection ────────────────────────────────────
        # Fail-safe by design: any error here (API, quota, sheets, parsing)
        # logs a warning and falls through to the existing round-robin flow,
        # so current behavior is never affected.
        gsc_selection = None
        try:
            from services.gsc_selector import select_topic_via_gsc
            gsc_selection = select_topic_via_gsc(self.brand)
        except Exception as gsc_err:
            print(f"⚠️ GSC selection unavailable ({gsc_err}); using round-robin", flush=True)

        if gsc_selection:
            sheet_name = gsc_selection["tab"]
            topics_raw_data = convert_sheet_row_to_file_format(gsc_selection["row"])
            row_number = gsc_selection["row_number"]
            print(
                f"🎯 Topic selected via GSC opportunity '{gsc_selection['keyword']}' "
                f"(tab: {sheet_name}, row: {row_number})",
                flush=True,
            )
        else:
            # ── Fallback: existing round-robin selection (unchanged) ─────
            sheet_name = get_next_tab()

            if not sheet_name:
                print("No approved topics found in any tab. Exiting gracefully.")
                return {
                    "status": "skipped",
                    "message": "No approved topics found in any tab"
                }
            print("going down further")
            # Get first approved topic from that tab
            result = get_topic_from_sheet(sheet_name)
            if not result:
                print(f"No approved topics in {sheet_name}, skipping.")
                return
            topics_raw_data, row_number = result
        print(f"sheet data {topics_raw_data}")
        allowed_products = extract_product_names(self.products)
        post_topic = topics_raw_data.pop("topic")
        product_name = topics_raw_data.pop("product")
        platform = topics_raw_data.pop("platform")
 
        # Get product info
        try:
            product_info = get_productInfo(product_name, platform, self.products, self.brand)
        except ValueError as e:
            print(f"❌ Product info error: {e}. Skipping.")
            return {
                "status": "skipped",
                "message": str(e)
            }
        
        print(f"product info -- {product_info}")
       
        isCloud = "cloud" in product_info["ProductName"].lower()
        post_topic = capitalize_file_formats_for_title(post_topic, FILE_FORMAT_MAPPINGS)

        print(f"[METRICS DEBUG] After seo_title => api_call_count: {self.metrics.api_call_count}, token_usage: {self.metrics.token_usage['total_tokens']}", flush=True)

        if isCloud:
            product_name = product_name.split(' Cloud')[0]

        # Start metrics tracking
        self.metrics.start_job(
            product=product_name,
            platform=platform,
            website=self.brand
        )
        product_name = product_info.get("ProductName")
        
        try:
            context = prepare_context(product_info) + cloud_dashboard_context(self.brand)
            
            print("📚 Connecting to fetch_category_related_articles MCP server")
            related_links = await fetch_category_related_articles(
                post_topic, 
                product_name, 
                product_info.get('BlogsURL'), 
                3
            )
            # ── Record HTTP calls made by the MCP scraper ────────────────────
            scan_stats = related_links.get("scan_stats", {}) if isinstance(related_links, dict) else {}
            http_calls = scan_stats.get("tier1_scanned", 0) + scan_stats.get("tier2_scanned", 0)
            if http_calls:
                self.metrics.record_http_call(
                    count=http_calls,
                    caller="fetch_category_related_articles"
                )
            # ─────────────────────────────────────────────────────────────────
        
            primary = topics_raw_data.get("keywords", {}).get("primary", [])
            secondary = topics_raw_data.get("keywords", {}).get("secondary", [])
            target_persona = topics_raw_data.get("target_persona", "")
            blog_post_angle = topics_raw_data.get("angle", "")
            long_tail_keywords = topics_raw_data.get("keywords", {}).get("long_tail", [])
            semantic_keywords = topics_raw_data.get("keywords", {}).get("semantic", [])
            other_important_and_relevant_things = topics_raw_data.get("other_notes", "")
            blog_outline = topics_raw_data.get("outline")

            print(f"primary -- {primary}", flush=True)
            print(f"secondary -- {secondary}", flush=True)
            print(f"target persona -- {target_persona}", flush=True)
            print(f"Blog post angle -- {blog_post_angle}", flush=True)
            print(f"long_tail_keywords -- {long_tail_keywords}", flush=True)
            print(f"semantic_keywords -- {semantic_keywords}", flush=True)
            print(f"blog_outline -- {blog_outline}", flush=True)
            print(f"other_important_and_relevant_things -- {other_important_and_relevant_things}", flush=True)
            
            f_keywords = normalize_case_preserve_formats_in_keywords(primary + secondary, FILE_FORMAT_MAPPINGS)
            print(f"normalized f_keywords -- {f_keywords}")

         
            
            print(f" Generating content now. ")
            tags = await generate_tags_with_llm(post_topic,f_keywords, blog_outline, self.metrics )
            print(f"tags are -- {tags}")

            # ── Layout selection: sheet override -> signals -> anti-repeat ──
            try:
                recent_layouts = get_recent_layouts(product=sheet_name, limit=2)
            except Exception as layout_err:
                print(f"⚠️ Could not read recent layouts ({layout_err}), continuing without history")
                recent_layouts = []

            # Same brand|product key append_new_post below will write the
            # resulting choice back to - must match exactly or the
            # anti-repetition history silently never matches anything.
            heading_product = product_family_from_category(product_info.get("Category", ""))
            recent_headings = get_recent_headings(brand=self.brand, product=heading_product, limit=2)

            layout_choice = select_layout(
                topic=post_topic,
                angle=blog_post_angle,
                persona=target_persona,
                is_cloud=isCloud,
                recent_layouts=recent_layouts,
                override=topics_raw_data.get("layout", ""),
                recent_headings=recent_headings,
            )
            print(f"📐 Layout: {layout_choice.name} (reason: {layout_choice.reason})", flush=True)
            print(f"📐 Skeleton: {' -> '.join(layout_choice.skeleton())}", flush=True)
            # ─────────────────────────────────────────────────────────────────

            # ── Code snippet: single source-of-truth code. Tries a verified  ──
            # ── example from the product's Example-Agent repo first, then   ──
            # ── falls back to LLM generation (no repo / no verified match / ──
            # ── retrieval error). The whole post is built around this       ──
            # ── snippet, so a total failure - retrieval AND generation -    ──
            # ── aborts the run rather than letting the writer invent code.  ──
            print("💻 Obtaining source-of-truth code snippet...", flush=True)
            generated_code = await get_code_snippet(
                brand=self.brand,
                topic=post_topic,
                primary_keyword=f_keywords[0],
                platform=platform,
                product_name=product_name,
                context=context,
                outline=blog_outline,
                is_cloud=isCloud,
                max_retries=3,
                metrics=self.metrics,
            )
            if not generated_code:
                message = "Code snippet retrieval and generation both failed. Aborting blog generation."
                print(f"❌ {message}", flush=True)
                self.metrics.record_failure(message)
                self.metrics.end_job()
                await self.metrics.send_metrics_to_team()
                await self.metrics.send_metrics_to_prod()
                return {
                    "status": "error",
                    "message": message,
                    "run_id": self.metrics.run_id,
                    "token_usage": self.metrics.token_usage["total_tokens"],
                    "api_call_count": self.metrics.api_call_count,
                }
            # ─────────────────────────────────────────────────────────────────

            # Real GSC queries to ground the FAQ section in - non-fatal,
            # best-effort (see fetch_related_queries' docstring).
            from services.gsc_selector import fetch_related_queries
            faq_queries = fetch_related_queries(self.brand, post_topic, f_keywords)

            # ════════════════════════════════════════════════════════════════════
            # UPDATED: Using centralized LLM service instead of direct Agent creation
            # ════════════════════════════════════════════════════════════════════
            instructions = prompts.get_blog_writer_prompt(
                post_topic,
                f_keywords,
                blog_outline,
                related_links,
                context,
                author,
                target_persona,
                blog_post_angle,
                long_tail_keywords,
                semantic_keywords,
                other_important_and_relevant_things,
                tags,
                isCloud,
                allowed_products,
                layout_choice=layout_choice,
                generated_code=generated_code,
                faq_queries=faq_queries
            )
        
            result = await llm_service.run_agent(
                instructions=instructions,
                context=context,
                agent_name="blog-writer-agent",
                temperature=0.4,
                max_turns=10,
                max_tokens=16000
            )
            if not result or not result.final_output:
                print("⚠️ LLM returned empty output. Ending execution gracefully.")
                return {
                    "status": "skipped",
                    "message": "LLM returned empty output"
                }
            
             
            # ── Record token usage from the main blog-writing agent call ────
            self.metrics.record_llm_usage(
                input_tokens=result.token_usage["input_tokens"],
                output_tokens=result.token_usage["output_tokens"],
                caller="blog-writer-agent"
            )
            # ─────────────────────────────────────────────────────────────────
            # ════════════════════════════════════════════════════════════════════

            targets = {
                "primary_keyword": f_keywords[0],
                "target_keyword_count": 5,
                "min_words": settings.NUMBER_OF_BLOG_WORDS,
                # Tells seo_validator.py's required-sections check whether
                # Read More was actually expected on this post, so a post
                # that correctly omitted it (no related links, or
                # layouts.py's random skip) isn't penalized as "missing" it.
                "read_more_expected": bool(format_related_posts(related_links)) and layout_choice.include_read_more,
            }

            async def finalize_and_audit(content: str):
                """Strip any pre-frontmatter preamble, fix the meta description,
                clean up the markdown, then run the SEO audit."""
                content = strip_pre_frontmatter_preamble(content)
                content = repair_code_fences(content)
                fixed, was_fixed = await validate_and_fix_meta_description(content, metrics=self.metrics)
                if was_fixed:
                    print(f"✅ Meta description was corrected and is now valid (140-160 chars)", flush=True)
                    content = fixed
                content = clean_ai_generated_markdown(content)
                content = validate_markdown_links(content)
                return content, validate_seo_content(content, targets)

            # Validate and fix if needed
            result.final_output, report = await finalize_and_audit(result.final_output)
            print(f"[METRICS DEBUG] After meta_description => api_call_count: {self.metrics.api_call_count}, token_usage: {self.metrics.token_usage['total_tokens']}", flush=True)
            print(f" Content Generated, SEO Audit completed -- {report}", flush=True)

            # ── Bounded SEO revision loop ────────────────────────────────────
            # When the audit reports REVISION_NEEDED, feed the failed checks
            # back to the writer as targeted fix instructions and regenerate,
            # up to MAX_SEO_REVISIONS times, before giving up on the run.
            revision_attempt = 0
            while report.get("status") != "PASS" and revision_attempt < MAX_SEO_REVISIONS:
                revision_brief = build_seo_revision_brief(report, targets)
                if not revision_brief:
                    print("ℹ️  No actionable SEO fixes to feed back; stopping revision loop.", flush=True)
                    break

                revision_attempt += 1
                print(
                    f"🔁 SEO audit {report.get('status')} (score={report.get('score')}). "
                    f"Revision attempt {revision_attempt}/{MAX_SEO_REVISIONS}...",
                    flush=True,
                )

                revision_context = (
                    "Below is the current blog post draft. Revise it per the SEO "
                    "revision requirements in your instructions and return the "
                    "COMPLETE corrected post (frontmatter + body) with nothing else.\n\n"
                    f"{result.final_output}"
                )
                rev_result = await llm_service.run_agent(
                    instructions=instructions + "\n\n" + revision_brief,
                    context=revision_context,
                    agent_name="blog-writer-revision",
                    temperature=0.4,
                    max_turns=10,
                    max_tokens=16000,
                )
                if not rev_result or not rev_result.final_output:
                    print("⚠️  Revision returned empty output; keeping previous draft.", flush=True)
                    break

                self.metrics.record_llm_usage(
                    input_tokens=rev_result.token_usage["input_tokens"],
                    output_tokens=rev_result.token_usage["output_tokens"],
                    caller="blog-writer-revision",
                )
                result.final_output, report = await finalize_and_audit(rev_result.final_output)
                print(f" Re-audit after revision {revision_attempt} -- {report}", flush=True)
            # ────────────────────────────────────────────────────────────────

            if report.get("status") != "PASS":
                # Content failed its own SEO audit (e.g. too short, missing
                # required sections) — extract_blog_metadata regexes for a
                # frontmatter block that malformed content may not even have,
                # which previously crashed downstream with a raw KeyError on
                # blog_post_metadata["summary"] instead of just skipping this
                # run, same as the empty-LLM-output case above.
                print(
                    f"⚠️  SEO audit did not pass after {revision_attempt} revision attempt(s) "
                    f"(status={report.get('status')}, score={report.get('score')}). Skipping this run.",
                    flush=True,
                )
                return {
                    "status": "skipped",
                    "message": f"SEO audit failed: {report.get('status')}",
                    "report": report,
                    "revision_attempts": revision_attempt,
                }

            blog_post_metadata = extract_blog_metadata(result.final_output)

            jistified = await gist_injector(result.final_output, post_topic, blog_post_metadata["summary"], f'https://blog.{self.brand}{blog_post_metadata["url"]}')
            text_output = jistified.content[0].text
            data = json.loads(text_output)
            # final_content = data["jistified_content"]
            gist_url = data.get("gist_url", "")
           
           
            # Retrieved-snippet posts only (no-op for LLM-generated code):
            # drop secondary code blocks that reference an unverified API, then
            # link the source Example-Agent repo.
            result.final_output = strip_unverified_code_blocks(result.final_output, generated_code)
            result.final_output = inject_repo_example_reference(result.final_output, generated_code)

            final_content = inject_file_format_links(result.final_output, FILE_FORMAT_MAPPINGS, BASE_URL)

            # Drop the internal <!--[CODE_SNIPPET_*]--> scaffolding now that every
            # marker-dependent step has run.
            final_content = strip_snippet_markers(final_content)
            final_content = ensure_cloud_dashboard_link(final_content, self.brand)

            # Best-effort: weave links to related existing posts into the body
            # before it's written to disk. Never blocks the run - see
            # internal_linker.py's module docstring.
            final_content = await add_internal_links(
                brand=self.brand,
                product=product_family_from_category(product_info.get("Category", "")),
                platform=product_info.get("ProgrammingLanguage", platform),
                title=blog_post_metadata['title'],
                content=final_content,
            )

            print(f" Generating markdown file")
            file_res = await generate_markdown_file(
                title=post_topic,
                content=final_content,
                brand=self.brand
            )

            filepath = file_res.get("output", {}).get("filepath")
            folder_name = file_res.get("output", {}).get("folder_name")
            banner_location = f"../../content/blogPosts/{file_res['output']['brand_folder']}/{file_res['output']['folder_name']}/images/{slugify(post_topic)}.jpg"
            banner = await generate_blog_image(product_name, post_topic, "Left", banner_location)
            print(f"banner generated -- {banner}", flush=True)

            # Record success
            self.metrics.record_success(f"Blog post created: {filepath}")
            
            # End job and send metrics
            self.metrics.end_job()
            
            print(f"\n✅ Blog post generation completed!")
            print(f"📄 File: {filepath}")
            print(f"⏱️  Duration: {self.metrics.run_duration_ms}ms\n")
            
            # Print and send metrics
            self.metrics.print_summary()
            print("📊 Sending metrics to Google Script... ")
          
            metrics_sent_for_team = await self.metrics.send_metrics_to_team()
            metrics_sent_for_pro = await self.metrics.send_metrics_to_prod()
            
            if metrics_sent_for_team and metrics_sent_for_pro:
                print(f"Metrics sent successfully\n {metrics_sent_for_pro}",flush=True)
            else:
                print("Failed to send metrics (check logs)\n")
            

            self.log("---Execution started---")
            self.log(f"Topic-> {post_topic}")
            self.log(f"Layout-> {layout_choice.name} ({layout_choice.reason})")
            self.log(f"Brand-> {self.brand}")
            self.log(f"Keywords -> {topics_raw_data}")
            self.log(f"product info {product_info}")
            self.log(f" File path: {filepath}")
            self.log("---Execution ended---")
            try:
                mark_topic_as_generated(sheet_name, row_number)
            except Exception as mark_err:
                print(f"⚠️ Could not mark topic as generated (non-fatal): {mark_err}", flush=True)

            # Advance the rotation pointer only for round-robin picks so
            # GSC-driven picks never disturb the fallback rotation's fairness.
            if not gsc_selection:
                try:
                    update_last_processed_product(sheet_name)
                except Exception as state_err:
                    print(f"⚠️ Could not update rotation pointer (non-fatal): {state_err}", flush=True)

            # Write product name for GitHub Actions to read. Use the resolved
            # product's urlPrefix (same source of truth as the post content
            # itself), not sheet_name - sheet_name is only the rotation tab
            # label and can mismatch the topic's actual product.
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            with open(os.path.join(base_dir, "product_name.txt"), "w") as f:
                f.write(product_info.get("urlPrefix", sheet_name))

            save_blog_metadata_to_sheet(
                brand=self.brand,
                url= f'https://blog.{self.brand}{blog_post_metadata["url"]}',
                title=blog_post_metadata['title'],
                author=blog_post_metadata['author'],
                gist_url=gist_url,
                published_date=blog_post_metadata['date'],
                product=sheet_name,
                layout=layout_choice.name
                )

            append_new_post(
                brand=self.brand,
                product=product_family_from_category(product_info.get("Category", "")),
                platform=product_info.get("ProgrammingLanguage", platform),
                title=blog_post_metadata['title'],
                url=f"https://blog.{self.brand}{blog_post_metadata['url']}",
                date=blog_post_metadata['date'],
            )

            record_headings_used(
                brand=self.brand,
                product=heading_product,
                chosen={
                    "conclusion": layout_choice.heading_hints["conclusion"] if layout_choice.include_conclusion else HEADING_SKIP_SENTINEL,
                    "faqs": layout_choice.heading_hints["faqs"],
                    "read_more": layout_choice.heading_hints["read_more"] if layout_choice.include_read_more else HEADING_SKIP_SENTINEL,
                },
            )

            return {
                "folder_name": folder_name,
                "product": product_name,
                "platform": platform,
                "brand": self.brand,
                "layout": layout_choice.name,
                "SEO_Score": report["score"],
                "run_id": self.metrics.run_id,
                "duration_ms": self.metrics.run_duration_ms,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
                "status": "success"
            }

        except Exception as e:
            import traceback
            print(f"\n Blog generation failed!", flush=True)
            print(f"Error: {e}", flush=True)
            traceback.print_exc()
            
            # Record failure
            self.metrics.record_failure(str(e))
            self.metrics.end_job()
            
            # Print and send metrics even on failure
            self.metrics.print_summary()
            print(" Sending failure metrics...")
            await self.metrics.send_metrics_to_team()
            await self.metrics.send_metrics_to_prod()

            return {
                "status": "error",
                "message": str(e),
                "run_id": self.metrics.run_id,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
            }

    async def suggest_keywords(self, topic: str, product: str, platform: str) -> dict:
        """
        Real keyword suggestions for the dashboard's "Generate keywords"
        button - reuses the SAME SerpAPI + LLM-filter pipeline
        create_blog_from_manual_input() already calls when "merge with SERP"
        is checked (tools.mcp_tools.fetch_keywords_auto). Deliberately not a
        new pipeline: that prompt (utils/prompts.py: keyword_filter_prompt)
        already has a real SERP-empty fallback - if SerpAPI returns nothing
        relevant, it discards the candidate list and generates 4 fresh
        keywords from the topic/platform alone (its own STEP 3), so this
        method doesn't need to reimplement that fallback itself.

        No metrics/job tracking here on purpose - this is a quick lookup,
        not a generation run.

        Returns {"topic": ..., "keywords": {"main": [...], "long_tail": [...]}}
        - calls fetch_keywords_auto with expand=True so the popup can offer
        more picks (~8 main + ~4 long_tail) than the 3-4 the real generation
        pipeline targets; main/long_tail stay separate lists so the dashboard
        can render them as distinct sections instead of one flat list.
        """
        product_info = get_productInfo(product, platform, self.products, self.brand)
        keywords = await fetch_keywords_auto(topic, product_info.get("ProductName"), platform, expand=True)
        return {"topic": topic, "keywords": keywords}

    async def suggest_outline(self, topic: str, product: str, platform: str, keywords_text: str = "") -> dict:
        """
        Real outline suggestions for the dashboard's "Generate outline"
        button (mirrors suggest_keywords above). A single scoped LLM call
        (utils/helpers.py: generate_outline_with_llm) proposes 6 SEO-oriented
        section headings for the topic - incorporating whatever keywords the
        user has already entered in the Keywords field (if any), so the
        outline stays consistent with the post's target keywords. No
        external API needed here (unlike keywords, which need SerpAPI).

        No metrics/job tracking here on purpose - this is a quick lookup,
        not a generation run.

        Returns {"topic": ..., "outline": [str, ...]} - a flat list of
        headings, matching the Outline field's own comma-separated format
        (create_blog_from_manual_input splits it the same way).
        """
        product_info = get_productInfo(product, platform, self.products, self.brand)
        keywords = [k.strip() for k in keywords_text.split(",") if k.strip()]
        headings = await generate_outline_with_llm(topic, product_info.get("ProductName"), platform, keywords)
        return {"topic": topic, "outline": headings or []}

    async def create_blog_from_manual_input(
        self,
        author: str,
        product: str,
        platform: str,
        topic: str,
        outline_text: str = "",
        keywords_text: str = "",
        merge_with_serp: bool = False,
        layout_override: str = "",
        word_count: int = 0,
    ):
        """
        Generate a blog post from a user-supplied topic/outline/keywords
        instead of pulling from the approved-topics sheet. There is no sheet
        row for this run, so nothing gets marked as generated and the
        rotation pointer is untouched. This method never pushes anything to
        a downstream repo - the caller (workflow) is responsible for
        retrieving the generated folder, e.g. via an artifact upload.

        word_count, when > 0, overrides settings.NUMBER_OF_BLOG_WORDS for
        this run - both the writer prompt's target and the SEO audit's
        min_words floor read that setting directly (utils/prompts.py,
        validate_seo_content calls below). A per-process mutation is safe
        here: each CLI/Action invocation of this method is its own process,
        the same way NUMBER_OF_BLOG_WORDS is already set process-wide via
        .env today - this just gives one specific run its own value instead
        of whatever the environment happened to set (or didn't: the
        dashboard-request workflow never set this at all before word_count
        existed, so every such run's prompt literally asked for "0 words").
        """
        set_tracing_disabled(disabled=True)
        if word_count > 0:
            settings.NUMBER_OF_BLOG_WORDS = word_count

        try:
            product_info = get_productInfo(product, platform, self.products, self.brand)
        except ValueError as e:
            print(f"❌ Product info error: {e}. Aborting.", flush=True)
            return {"status": "error", "message": str(e)}

        isCloud = "cloud" in product_info["ProductName"].lower()
        post_topic = capitalize_file_formats_for_title(topic, FILE_FORMAT_MAPPINGS)
        product_name = product_info.get("ProductName")

        self.metrics.start_job(product=product_name, platform=platform, website=self.brand)

        try:
            context = prepare_context(product_info) + cloud_dashboard_context(self.brand)

            print("📚 Connecting to fetch_category_related_articles MCP server")
            related_links = await fetch_category_related_articles(
                post_topic,
                product_name,
                product_info.get('BlogsURL'),
                3
            )
            scan_stats = related_links.get("scan_stats", {}) if isinstance(related_links, dict) else {}
            http_calls = scan_stats.get("tier1_scanned", 0) + scan_stats.get("tier2_scanned", 0)
            if http_calls:
                self.metrics.record_http_call(count=http_calls, caller="fetch_category_related_articles")

            # ── Keywords: user-supplied, optionally merged with SERP research ──
            user_keywords = [k.strip() for k in keywords_text.split(",") if k.strip()]
            if not user_keywords:
                user_keywords = [post_topic]

            primary = [user_keywords[0]]
            secondary = user_keywords[1:]

            if merge_with_serp:
                print("🔍 Merging with SERP-based keyword research...", flush=True)
                serp_keywords = await fetch_keywords_auto(post_topic, product_name, platform)
                for kw in serp_keywords:
                    if kw not in primary and kw not in secondary:
                        secondary.append(kw)

            f_keywords = normalize_case_preserve_formats_in_keywords(primary + secondary, FILE_FORMAT_MAPPINGS)
            blog_outline = [item.strip() for item in outline_text.split(",") if item.strip()]
            allowed_products = extract_product_names(self.products)

            print(f" Generating content now. ")
            tags = await generate_tags_with_llm(post_topic, f_keywords, blog_outline, self.metrics)
            print(f"tags are -- {tags}")

            # ── Layout: explicit override wins outright, same mechanism as ──
            # ── the sheet-driven flow; empty/"auto" falls through to the   ──
            # ── normal signal-based weighted selection.                    ──
            # Same brand|product key append_new_post below writes the
            # resulting choice back to.
            recent_headings = get_recent_headings(brand=self.brand, product=product, limit=2)

            layout_choice = select_layout(
                topic=post_topic,
                angle="",
                persona="",
                is_cloud=isCloud,
                recent_layouts=[],
                override=layout_override,
                recent_headings=recent_headings,
            )
            print(f"📐 Layout: {layout_choice.name} (reason: {layout_choice.reason})", flush=True)
            print(f"📐 Skeleton: {' -> '.join(layout_choice.skeleton())}", flush=True)

            # ── Code snippet: verified repo example first, LLM generation   ──
            # ── as fallback - same source-of-truth step and abort-on-      ──
            # ── total-failure contract as the automated flow.              ──
            print("💻 Obtaining source-of-truth code snippet...", flush=True)
            generated_code = await get_code_snippet(
                brand=self.brand,
                topic=post_topic,
                primary_keyword=f_keywords[0],
                platform=platform,
                product_name=product_name,
                context=context,
                outline=blog_outline,
                is_cloud=isCloud,
                max_retries=3,
                metrics=self.metrics,
            )
            if not generated_code:
                message = "Code snippet retrieval and generation both failed. Aborting blog generation."
                print(f"❌ {message}", flush=True)
                self.metrics.record_failure(message)
                self.metrics.end_job()
                return {
                    "status": "error",
                    "message": message,
                    "run_id": self.metrics.run_id,
                    "token_usage": self.metrics.token_usage["total_tokens"],
                    "api_call_count": self.metrics.api_call_count,
                }

            # Real GSC queries to ground the FAQ section in - non-fatal,
            # best-effort (see fetch_related_queries' docstring).
            from services.gsc_selector import fetch_related_queries
            faq_queries = fetch_related_queries(self.brand, post_topic, f_keywords)

            instructions = prompts.get_blog_writer_prompt(
                post_topic,
                f_keywords,
                blog_outline,
                related_links,
                context,
                author,
                "",
                "",
                [],
                [],
                "",
                tags,
                isCloud,
                allowed_products,
                layout_choice=layout_choice,
                generated_code=generated_code,
                faq_queries=faq_queries
            )

            result = await llm_service.run_agent(
                instructions=instructions,
                context=context,
                agent_name="blog-writer-agent",
                temperature=0.4,
                max_turns=10,
                max_tokens=16000
            )
            if not result or not result.final_output:
                print("⚠️ LLM returned empty output. Ending execution gracefully.")
                return {
                    "status": "skipped",
                    "message": "LLM returned empty output"
                }

            self.metrics.record_llm_usage(
                input_tokens=result.token_usage["input_tokens"],
                output_tokens=result.token_usage["output_tokens"],
                caller="blog-writer-agent"
            )

            targets = {
                "primary_keyword": f_keywords[0],
                "target_keyword_count": 5,
                "min_words": settings.NUMBER_OF_BLOG_WORDS,
                # Tells seo_validator.py's required-sections check whether
                # Read More was actually expected on this post, so a post
                # that correctly omitted it (no related links, or
                # layouts.py's random skip) isn't penalized as "missing" it.
                "read_more_expected": bool(format_related_posts(related_links)) and layout_choice.include_read_more,
            }

            async def finalize_and_audit(content: str):
                """Same pipeline as the autonomous path: strip preamble, repair
                fences, fix meta description, clean markdown, then SEO-audit."""
                content = strip_pre_frontmatter_preamble(content)
                content = repair_code_fences(content)
                fixed, was_fixed = await validate_and_fix_meta_description(content, metrics=self.metrics)
                if was_fixed:
                    content = fixed
                content = clean_ai_generated_markdown(content)
                content = validate_markdown_links(content)
                return content, validate_seo_content(content, targets)

            result.final_output, report = await finalize_and_audit(result.final_output)
            print(f" Content Generated, SEO Audit completed -- {report}", flush=True)

            # ── Bounded SEO revision loop (same shape as the autonomous path) ──
            # Manual mode never silently skips a run - a still-failing audit
            # after MAX_SEO_REVISIONS attempts is surfaced via blocked.txt so
            # the requester still gets a PR, just flagged as blocked.
            revision_attempt = 0
            while report.get("status") != "PASS" and revision_attempt < MAX_SEO_REVISIONS:
                revision_brief = build_seo_revision_brief(report, targets)
                if not revision_brief:
                    print("ℹ️  No actionable SEO fixes to feed back; stopping revision loop.", flush=True)
                    break

                revision_attempt += 1
                print(
                    f"🔁 SEO audit {report.get('status')} (score={report.get('score')}). "
                    f"Revision attempt {revision_attempt}/{MAX_SEO_REVISIONS}...",
                    flush=True,
                )

                revision_context = (
                    "Below is the current blog post draft. Revise it per the SEO "
                    "revision requirements in your instructions and return the "
                    "COMPLETE corrected post (frontmatter + body) with nothing else.\n\n"
                    f"{result.final_output}"
                )
                rev_result = await llm_service.run_agent(
                    instructions=instructions + "\n\n" + revision_brief,
                    context=revision_context,
                    agent_name="blog-writer-revision",
                    temperature=0.4,
                    max_turns=10,
                    max_tokens=16000,
                )
                if not rev_result or not rev_result.final_output:
                    print("⚠️  Revision returned empty output; keeping previous draft.", flush=True)
                    break

                self.metrics.record_llm_usage(
                    input_tokens=rev_result.token_usage["input_tokens"],
                    output_tokens=rev_result.token_usage["output_tokens"],
                    caller="blog-writer-revision",
                )
                result.final_output, report = await finalize_and_audit(rev_result.final_output)
                print(f" Re-audit after revision {revision_attempt} -- {report}", flush=True)
            # ────────────────────────────────────────────────────────────────

            blocked_reason = None
            if report.get("status") != "PASS":
                blocked_reason = (
                    f"SEO audit did not pass after {revision_attempt} revision attempt(s) "
                    f"(status={report.get('status')}, score={report.get('score')})."
                )
                print(f"⚠️  {blocked_reason} Draft will still be opened for review, marked blocked.", flush=True)

            blog_post_metadata = extract_blog_metadata(result.final_output)

            jistified = await gist_injector(result.final_output, post_topic, blog_post_metadata.get("summary", ""), f'https://blog.{self.brand}{blog_post_metadata.get("url", "")}')
            text_output = jistified.content[0].text
            data = json.loads(text_output)
            gist_url = data.get("gist_url", "")

            # Retrieved-snippet posts only (no-op for LLM-generated code):
            # drop secondary code blocks that reference an unverified API, then
            # link the source Example-Agent repo.
            result.final_output = strip_unverified_code_blocks(result.final_output, generated_code)
            result.final_output = inject_repo_example_reference(result.final_output, generated_code)

            final_content = inject_file_format_links(result.final_output, FILE_FORMAT_MAPPINGS, BASE_URL)

            # Drop the internal <!--[CODE_SNIPPET_*]--> scaffolding now that every
            # marker-dependent step has run.
            final_content = strip_snippet_markers(final_content)
            final_content = ensure_cloud_dashboard_link(final_content, self.brand)

            # Best-effort: weave links to related existing posts into the body
            # before it's written to disk. Never blocks the run - see
            # internal_linker.py's module docstring.
            final_content = await add_internal_links(
                brand=self.brand,
                product=product,
                platform=product_info.get("ProgrammingLanguage", platform),
                title=blog_post_metadata.get("title") or post_topic,
                content=final_content,
            )

            print(f" Generating markdown file")
            file_res = await generate_markdown_file(
                title=post_topic,
                content=final_content,
                brand=self.brand
            )

            filepath = file_res.get("output", {}).get("filepath")
            folder_name = file_res.get("output", {}).get("folder_name")
            full_path = file_res.get("output", {}).get("full_path")
            banner_location = f"../../content/blogPosts/{file_res['output']['brand_folder']}/{file_res['output']['folder_name']}/images/{slugify(post_topic)}.jpg"
            banner = await generate_blog_image(product_name, post_topic, "Left", banner_location)
            print(f"banner generated -- {banner}", flush=True)

            # ── No topic-sheet row exists for this run: nothing to mark as ──
            # ── generated and no rotation pointer to advance. Product name ──
            # ── is still written out (same as the automated flow) so a     ──
            # ── caller workflow can commit/PR the result the same way.     ──
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            with open(os.path.join(base_dir, "product_name.txt"), "w") as f:
                f.write(product_info.get("urlPrefix", product))

            if blocked_reason:
                with open(os.path.join(base_dir, "blocked.txt"), "w") as f:
                    f.write(blocked_reason)
            else:
                # Same Consolidated + weekly metadata rows the autonomous flow
                # writes. Skipped for blocked drafts (they failed the SEO audit
                # and are not meant to go live as-is). Non-fatal: the draft is
                # already generated, a sheet hiccup must not fail the run.
                try:
                    save_blog_metadata_to_sheet(
                        brand=self.brand,
                        url=f'https://blog.{self.brand}{blog_post_metadata.get("url") or ""}',
                        title=blog_post_metadata.get("title") or post_topic,
                        author=blog_post_metadata.get("author") or author,
                        gist_url=gist_url,
                        published_date=blog_post_metadata.get("date") or "",
                        product=product,
                        layout=layout_choice.name,
                    )
                except Exception as sheet_err:
                    print(f"⚠️ Could not save blog metadata to Google Sheets (non-fatal): {sheet_err}", flush=True)

                append_new_post(
                    brand=self.brand,
                    product=product,
                    platform=product_info.get("ProgrammingLanguage", platform),
                    title=blog_post_metadata.get("title") or post_topic,
                    url=f"https://blog.{self.brand}{blog_post_metadata.get('url') or ''}",
                    date=blog_post_metadata.get("date") or "",
                )

                record_headings_used(
                    brand=self.brand,
                    product=product,
                    chosen={
                        "conclusion": layout_choice.heading_hints["conclusion"] if layout_choice.include_conclusion else HEADING_SKIP_SENTINEL,
                        "faqs": layout_choice.heading_hints["faqs"],
                        "read_more": layout_choice.heading_hints["read_more"] if layout_choice.include_read_more else HEADING_SKIP_SENTINEL,
                    },
                )

            self.metrics.record_success(f"Blog post created: {filepath}")
            self.metrics.end_job()

            print(f"\n✅ Blog post generation completed!")
            print(f"📄 File: {filepath}")
            print(f"⏱️  Duration: {self.metrics.run_duration_ms}ms\n")

            self.metrics.print_summary()
            print("📊 Sending metrics to Google Script... ")

            metrics_sent_for_team = await self.metrics.send_metrics_to_team()
            metrics_sent_for_pro = await self.metrics.send_metrics_to_prod()

            if metrics_sent_for_team and metrics_sent_for_pro:
                print(f"Metrics sent successfully\n {metrics_sent_for_pro}", flush=True)
            else:
                print("Failed to send metrics (check logs)\n")

            return {
                "folder_name": folder_name,
                "folder_path": full_path,
                "product": product_name,
                "platform": platform,
                "brand": self.brand,
                "layout": layout_choice.name,
                "SEO_Score": report["score"],
                "run_id": self.metrics.run_id,
                "duration_ms": self.metrics.run_duration_ms,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
                "status": "blocked" if blocked_reason else "success",
                "blocked_reason": blocked_reason,
            }

        except Exception as e:
            import traceback
            print(f"\n Blog generation failed!", flush=True)
            print(f"Error: {e}", flush=True)
            traceback.print_exc()

            self.metrics.record_failure(str(e))
            self.metrics.end_job()
            self.metrics.print_summary()

            return {
                "status": "error",
                "message": str(e),
                "run_id": self.metrics.run_id,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
            }

    async def revise_blog_draft(self, draft_path: str, instruction: str, product: str = "", platform: str = ""):
        """
        Apply one targeted, human-instructed edit to an already-generated
        draft in place, instead of regenerating the whole post. Used by the
        refine flow: a reviewer reads an open PR and asks for a specific
        change ("shorten the intro", "remove the licensing section").

        product/platform: the ORIGINAL request's values, recovered by the
        caller from the draft's PR (see aspose_cloud_blog_refine.yml) - this
        function has no other way to know them, since a revise run only
        receives a file path. Both default to "" so metrics land exactly as
        they did before this parameter existed when the caller can't supply
        them (e.g. a PR opened before this was added).

        Section-aware by construction (utils/section_editor.py): the
        instruction is classified against the draft's ACTUAL heading list
        and frontmatter field names - never its content - into either a
        deterministic operation (done entirely in code, the LLM never sees
        the document) or a generative rewrite of exactly ONE section/field
        (the LLM sees only that fragment, never the rest of the post).
        Frontmatter, code blocks, and every untouched section are excluded
        by construction, not by prompt instruction - the previous
        whole-document "return the complete post, leave everything else
        exactly as it is" approach relied entirely on the LLM honoring that
        instruction, which already caused one real bug (a section-removal
        request was silently ignored). An instruction that doesn't map to a
        single section/field (spans several sections, names something that
        doesn't exist, is too vague) is REJECTED before any edit is
        attempted, rather than guessed at - reported back the same way an
        error is, so the reviewer sees why in the PR comment.

        The SEO audit still runs on a successful edit and is reported for
        visibility, but only blocks the run if the audit provides an actual
        error, not on score alone - same as before.
        """
        set_tracing_disabled(disabled=True)
        # "revise" is only a fallback label for metrics when the caller
        # couldn't recover the original product (old PR, parse failure) -
        # never a real product name. Resolve to the FULL product name (e.g.
        # "Conholdate.Total for .NET"), matching how a normal request
        # records it (product_info's ProductName, not the bare family name
        # recovered from the PR) - best-effort: an unresolvable combination
        # falls back to the raw recovered value rather than failing the
        # revision itself over a metrics-only concern.
        metrics_product = product or "revise"
        if product and platform:
            try:
                metrics_product = get_productInfo(product, platform, self.products, self.brand).get(
                    "ProductName", product
                )
            except ValueError:
                pass
        self.metrics.start_job(product=metrics_product, platform=platform, website=self.brand)

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def write_status(status: str, message: str = "", **extra):
            """Deterministic exit signal for the calling workflow to read -
            it can't rely on the return value (this runs as a CLI subprocess)
            or on stdout parsing, and process exit code alone can't carry a
            human-readable reason."""
            payload = {"status": status, "message": message, **extra}
            with open(os.path.join(base_dir, "revise_status.json"), "w") as f:
                json.dump(payload, f)

        try:
            if not os.path.exists(draft_path):
                message = f"Draft not found at {draft_path}"
                print(f"❌ {message}", flush=True)
                self.metrics.record_failure(message)
                self.metrics.end_job()
                write_status("error", message)
                return {"status": "error", "message": message}

            with open(draft_path, "r", encoding="utf-8") as f:
                current_content = f.read()

            try:
                edit_report = await classify_and_apply(current_content, instruction)
            except SectionEditError as e:
                # Only raised when section-aware editing isn't possible at
                # all (no frontmatter, unparseable YAML, CRLF draft) - an
                # unmatched/ambiguous INSTRUCTION is a normal "reject"
                # report below, not an exception.
                message = f"Draft could not be edited safely: {e}"
                print(f"❌ {message}", flush=True)
                self.metrics.record_failure(message)
                self.metrics.end_job()
                write_status("error", message)
                return {"status": "error", "message": message}

            usage = edit_report.get("token_usage") or {}
            if usage.get("total_tokens"):
                self.metrics.record_llm_usage(
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    caller="blog-writer-revise",
                )

            if edit_report["kind"] == "reject":
                message = f"Instruction not applied: {edit_report['reason']}"
                print(f"⚠️  {message}", flush=True)
                self.metrics.record_failure(message)
                self.metrics.end_job()
                write_status("rejected", message)
                return {"status": "rejected", "message": message, "instruction": instruction}

            revised_content = edit_report["content"]

            fm = extract_blog_metadata(revised_content)
            primary_keyword_guess = fm.get("title", "")
            report = validate_seo_content(
                revised_content,
                {"primary_keyword": primary_keyword_guess, "target_keyword_count": 5, "min_words": settings.NUMBER_OF_BLOG_WORDS},
            )
            print(f" Re-audit after revision (informational) -- {report}", flush=True)

            blocked_reason = report.get("error")
            if blocked_reason:
                print(f"⚠️  Revised content failed to parse: {blocked_reason}", flush=True)
                self.metrics.record_failure(blocked_reason)
                self.metrics.end_job()
                write_status("error", blocked_reason)
                return {"status": "error", "message": blocked_reason}

            with open(draft_path, "w", encoding="utf-8") as f:
                f.write(revised_content)

            self.metrics.record_success(f"Draft revised: {draft_path}")
            self.metrics.end_job()
            print(f"\n✅ Draft revised ({edit_report['operation']} on {edit_report['target']}): {draft_path}\n", flush=True)

            self.metrics.print_summary()
            print("📊 Sending metrics to Google Script... ")
            metrics_sent_for_team = await self.metrics.send_metrics_to_team()
            metrics_sent_for_pro = await self.metrics.send_metrics_to_prod()
            if metrics_sent_for_team and metrics_sent_for_pro:
                print(f"Metrics sent successfully\n {metrics_sent_for_pro}", flush=True)
            else:
                print("Failed to send metrics (check logs)\n")

            # Step 5 of the section-aware revise plan: a visible flag for
            # the human reviewer when the edit touched lines outside its
            # claimed target - not a hard gate, since section-aware diffing
            # alone already eliminates the bug class this feature exists to
            # close; a gate can be added later if this proves not enough.
            outside = edit_report.get("lines_changed_outside_section")
            status_message = f"Draft revised per: {instruction} [{edit_report['operation']} on {edit_report['target']}]"
            if outside:
                status_message += (
                    f"\n\n⚠️ {outside} line(s) changed outside the target section - "
                    "please review the diff carefully before merging."
                )

            write_status(
                "success",
                status_message,
                SEO_Score=report.get("score"),
                SEO_status=report.get("status"),
                operation=edit_report["operation"],
                target=edit_report["target"],
                lines_changed_outside_section=outside,
            )
            return {
                "status": "success",
                "draft_path": draft_path,
                "instruction": instruction,
                "operation": edit_report["operation"],
                "target": edit_report["target"],
                "lines_changed_outside_section": outside,
                "SEO_Score": report.get("score"),
                "SEO_status": report.get("status"),
                "run_id": self.metrics.run_id,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
            }

        except Exception as e:
            import traceback
            print(f"\n Draft revision failed!", flush=True)
            print(f"Error: {e}", flush=True)
            traceback.print_exc()

            self.metrics.record_failure(str(e))
            self.metrics.end_job()
            write_status("error", str(e))

            return {
                "status": "error",
                "message": str(e),
                "run_id": self.metrics.run_id,
                "token_usage": self.metrics.token_usage["total_tokens"],
                "api_call_count": self.metrics.api_call_count,
            }