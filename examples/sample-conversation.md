# Picking a static site generator for a docs site

- Conversation ID: 00000000-0000-0000-0000-000000000000
- Created: 2026-04-12T14:03:21+00:00
- Updated: 2026-04-12T14:11:08+00:00
- Model: gpt-5-3
- Project: Internal Docs

---

## user (2026-04-12T14:03:21+00:00)

I need to publish a small docs site for an internal tool. Maybe twenty
pages, mostly Markdown, occasional code samples. I want something that
builds in under five seconds and does not require a JavaScript
framework to render. What are my real options in 2026?

## assistant (2026-04-12T14:03:58+00:00)

Three serious options for that scope:

1. **MkDocs with the Material theme.** Python, configuration is a single
   YAML file, builds a twenty-page site in well under a second.
   Excellent search out of the box. Best fit if your team already has
   Python tooling.
2. **Hugo.** Single Go binary, fastest builds of anything in this class
   (sub-second even for hundreds of pages). Templating is powerful but
   has a learning curve. Best fit if build speed matters more than
   theming convenience.
3. **Eleventy.** Node, but the runtime output is plain HTML with no JS
   framework. Most flexible templating model of the three. Best fit if
   your team writes JavaScript anyway and wants the template language
   to feel familiar.

For twenty pages, all three will build instantly. The real decision is
which toolchain your team already maintains. Pick the one whose
language you already deploy.

---

## user (2026-04-12T14:09:42+00:00)

We are mostly a Python shop. MkDocs Material it is. Any gotchas before
I start?

## assistant (2026-04-12T14:11:08+00:00)

Three to keep in mind:

- Pin the `mkdocs-material` version in `requirements.txt`. The theme
  ships breaking changes between minor versions occasionally; an
  unpinned install can re-theme your site on the next CI run.
- The default search uses lunr.js client-side. If your site grows past
  a few hundred pages, switch to the `material.search.suggest` plugin
  or a server-side index.
- `mkdocs serve` watches files but does not always pick up new pages in
  the nav. If a new page does not appear, restart the dev server.

For a twenty-page internal site, none of those will bite you on day
one. They are the things you will hit in month six.
