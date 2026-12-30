# bruno-aguirre.com

Static personal site (Bruno Sebastian Aguirre) deployed to Cloudflare Pages.

- Live: https://www.bruno-aguirre.com
- Repo: github.com/brunosaguirre/bruno-aguirre-com (branch `main`)
- Deploy: GitHub Actions on push to `main` -> `wrangler pages deploy . --project-name=bruno-aguirre-com`. Any push publishes.
- Pages: `index.html`, `cv.html` (CV HTML + `cv.pdf`), `inside_an_llm_interactive_visual_journey.html`,
  `llm_prompt_lifecycle_visualizer.html`, `hermes_agent_harness_architecture.html`,
  `hermes_agentic_architecture_loop_specification.html`, `orinoco-energy-procurement/DEMO.html`.
- Shared assets: `og-image.png`, `favicon.svg`, `favicon.ico`, `robots.txt`, `sitemap.xml`, `404.html`.
- Never publish: `company/`, `pages/`, `landing-page/`, `test.png`, `.wrangler/` (gitignored).

## Review loop

`python3 scripts/site_review.py` is the deterministic audit (broken links, untracked linked files,
soft 404s, metadata/SEO/a11y, live-vs-HEAD drift). Exit 1 on any fail.

`cv.pdf` must stay in sync with the current CV at `~/Documents/CV/current/`.

Full workflow, content/services review criteria and guardrails: Hermes skill
`bruno-aguirre-site-review` (runs weekly via cron; prompt-driven).
