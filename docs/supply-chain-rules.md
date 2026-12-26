# Supply Chain Agent — Rulebook

This document defines the rules for converting a completed draftgraph job folder into a publish-ready MDX file for a Next.js + MDX site.

---

## 1. Input: Job Folder Structure

A completed job folder has this structure:

```
<job_folder>/
├── final/
│   ├── article.md              # clean article body (no frontmatter)
│   └── article_with_images.md  # article body with image references
├── images/
│   ├── main.png                # hero image
│   ├── content_1.png           # in-article images
│   ├── content_2.png
│   └── prompts.json            # image metadata (titles, placements)
├── plan/
│   ├── chosen_plan.json        # title, subtitle, style, audience, sections
│   ├── angles.json             # alternative angles considered
│   └── search_queries.json     # research queries used
├── seo/
│   └── seo_report.json         # SEO title, meta description, keywords
├── state.json                  # job metadata (topic, preferences, status)
└── usage.json                  # token usage tracking
```

---

## 2. Output: MDX File with Frontmatter

The agent produces a single `.mdx` file ready to drop into `content/articles/`.

### 2.1 Filename (Slug)

Generate the slug from the SEO title (`seo_report.json → title_tag.suggested`):

```
Rules:
1. Take seo_report.title_tag.suggested
2. Lowercase everything
3. Replace spaces with hyphens
4. Remove all characters except a-z, 0-9, and hyphens
5. Collapse multiple hyphens into one
6. Trim leading/trailing hyphens
7. Max 60 characters (truncate at last full word)
```

Example: `"Why We Still Don't Know How Pyramids Were Built"` → `why-we-still-dont-know-how-pyramids-were-built`

Output file: `why-we-still-dont-know-how-pyramids-were-built.mdx`

### 2.2 Frontmatter Schema

```yaml
---
# REQUIRED — sourced from job data
title: string          # the first chosen_plan.headline_options entry ≤70 chars (see table below)
subtitle: string       # from chosen_plan.chosen_angle.description (first sentence, ≤120 chars)
date: string           # today's date in YYYY-MM-DD format
tags: string[]         # derived from seo_report.secondary_keywords (see Tag Rules below)
excerpt: string        # from seo_report.meta_description.suggested

# REQUIRED — SEO fields
seoTitle: string       # seo_report.title_tag.suggested if ≤60 chars (see table below)
seoDescription: string # from seo_report.meta_description.suggested
keywords: string[]     # primary + all secondary keywords from seo_report

# OPTIONAL
style: string          # from state.json → preferences.style OR chosen_plan.voice_guide (summarize to 2-3 words)
readingTime: number    # calculate from article word count ÷ 230 (average reading speed), round up
ogImage: string        # "/images/og-default.png" (default) or per-article OG if generated
---
```

### 2.3 Tag Rules

Tags are derived from SEO keywords, NOT invented freely.

```
Rules:
1. Read seo_report.secondary_keywords[].keyword
2. Extract the core topic from each keyword:
   - "pyramid construction mystery" → "history"
   - "ancient Egyptian engineering" → "engineering"  
   - "modern technology and pyramids" → "technology"
3. Also check chosen_plan.chosen_angle.target_audience for topic hints
4. Normalize to lowercase, hyphenated slugs: "creative writing" → "creative-writing"
5. Check existing tags in content/articles/*.mdx frontmatter
   - PREFER existing tags over new ones (consistency)
   - If a new tag is close to an existing one, use the existing one
6. Include 2-5 tags per article
7. Order: most relevant tag first (this becomes the primary tag shown on cards)
```

### 2.4 Keyword Assembly

```
Rules:
1. keywords[0] = seo_report.primary_keyword.keyword
2. keywords[1..n] = seo_report.secondary_keywords[].keyword (in order)
3. Keep all keywords exactly as they appear in the SEO report
4. Do NOT deduplicate similar phrases — search engines treat them differently
```

---

## 3. Source Field Mapping

| Frontmatter field | Source file | JSON path | Fallback |
|---|---|---|---|
| `title` | `plan/chosen_plan.json` | the first of `.headline_options[]`, then `.chosen_angle.title`, then the SEO title, that is ≤70 chars | the first of those, shortened at a word boundary |
| `subtitle` | `plan/chosen_plan.json` | `.chosen_angle.description` (first sentence) | omit |
| `date` | — | today's date (`YYYY-MM-DD`) | — |
| `tags` | `seo/seo_report.json` | derived from the keywords and the chosen angle (still tagged when the SEO report has no keywords); a single tag gets `general` as its second | `["general"]` — only if tagging fails outright, and then validation blocks the publish |
| `style` | `state.json` | `.preferences.style` | infer from `chosen_plan.voice_guide` |
| `excerpt` | `seo/seo_report.json` | `.meta_description.suggested` | first 1-2 sentences of article |
| `seoTitle` | `seo/seo_report.json` | `.title_tag.suggested` (a plain string is accepted too) if ≤60 chars | the first of `title`, then the other headline options, that is ≤60 chars; else the suggestion shortened at a word boundary |
| `seoDescription` | `seo/seo_report.json` | `.meta_description.suggested` | same as `excerpt` |
| `keywords` | `seo/seo_report.json` | `.primary_keyword.keyword` + `.secondary_keywords[].keyword` | `tags` |
| `readingTime` | `final/article.md` | word count ÷ 230, rounded up | — |
| `ogImage` | — | `"/images/og-default.png"` | — |

---

## 4. Article Body Processing

### 4.1 Choose the article source

```
Rules:
1. If final/article_with_images.md exists → use it (has image references baked in)
2. If it does NOT exist (no images were requested) → fall back to final/article.md
3. Never fail just because article_with_images.md is missing
```

### 4.2 Image Path Rewriting

```
Rules:
1. Find all image references: ![alt](../images/filename.png)
2. Rewrite paths to: ![alt](/images/articles/<slug>/filename.png)
3. Keep the original alt text exactly as-is
```

Example:
```
BEFORE: ![Hero Image — The Evidence Gap](../images/main.png)
AFTER:  ![Hero Image — The Evidence Gap](/images/articles/why-we-still-dont-know-how-pyramids-were-built/main.png)
```

### 4.3 Link Handling

```
Rules:
1. Keep all markdown links as-is: [text](url)
2. Do NOT convert to MDX components
3. External links will open in new tabs (handled by site CSS/config)
```

### 4.4 Heading Levels

```
Rules:
1. Article body should use ### (h3) for section headings (NOT h1 or h2)
2. h1 is reserved for the article title (rendered from frontmatter)
3. h2 is reserved for "More from this site" and other page-level sections
4. If the article uses ## headings, downgrade them to ###
5. If the article uses # headings, downgrade them to ###
```

### 4.5 Section Dividers

```
Rules:
1. Keep --- (horizontal rules) between major sections
2. The site renders these as "* * *" styled dots, not lines
3. Do NOT add extra dividers — only keep what the author intended
```

### 4.6 MDX Safety

The site compiles articles as MDX, not plain markdown: `<` starts JSX and `{`/`}` a
JavaScript expression, so ordinary prose can fail the site's build.

```
Rules (outside fenced code blocks and inline code, which MDX treats literally):
1. Drop HTML comments — including the pipeline's own <!-- section:... --> markers
   (MDX has no HTML comments: "Unexpected character `!` before name")
2. Turn autolinks <https://...> into [https://...](https://...)
3. Backslash-escape every remaining <, { and } (already-escaped ones stay as they are)
```

---

## 5. Image File Copying

```
Rules:
1. Create directory: public/images/articles/<slug>/
2. Copy ALL files from <job_folder>/images/ EXCEPT prompts.json
3. Keep original filenames (main.png, content_1.png, etc.)
4. Do NOT rename, resize, or compress — Next.js handles optimization
```

---

## 6. Validation Checklist

Before writing the final MDX file, validate:

- [ ] **Title** is ≤ 70 characters
- [ ] **seoTitle** is ≤ 60 characters
- [ ] **seoDescription** is ≤ 155 characters
- [ ] **excerpt** is ≤ 200 characters
- [ ] **tags** has 2-5 items
- [ ] **keywords** has at least 2 items
- [ ] **date** is valid YYYY-MM-DD format
- [ ] **readingTime** is a positive integer
- [ ] All image paths in body are rewritten to `/images/articles/<slug>/`
- [ ] No h1 or h2 headings in article body (h3+ only)
- [ ] All image files exist in `public/images/articles/<slug>/`
- [ ] Slug does not conflict with existing articles in `content/articles/`
- [ ] No duplicate title matches existing articles

---

## 7. Warnings

The agent should WARN (not block) if:

- A tag is used for the first time (not in any existing article)
- The article is unusually short (< 800 words) or long (> 4000 words)
- The SEO report is missing — use these fallbacks:
  - `seoTitle` → same as `title` (from chosen_plan)
  - `seoDescription` → first 1-2 sentences of the article body (≤155 chars)
  - `excerpt` → same as `seoDescription` fallback
  - `keywords` → same as `tags`
  - `tags` → `["general"]`
- Any image referenced in the article body is missing from the images folder
- The seoTitle exceeds 60 characters

---

## 8. Example Output

Given the pyramid article job folder, the agent produces:

**File:** `content/articles/why-we-still-dont-know-how-pyramids-were-built.mdx`

```yaml
---
title: "We Know Who Built the Pyramids. We Just Can't Prove How."
subtitle: "The greatest engineering mystery isn't about aliens — it's about missing records"
date: "2026-04-03"
tags: ["history", "technology", "culture"]
style: "Investigative essay"
excerpt: "We know who built the Great Pyramid and roughly how blocks moved — but the full construction method remains genuinely unresolved. Here's why."
seoTitle: "Why We Still Don't Know How Pyramids Were Built"
seoDescription: "We know who built the Great Pyramid and roughly how blocks moved — but the full construction method remains genuinely unresolved. Here's why."
keywords: ["how were the pyramids built", "pyramid construction mystery", "Great Pyramid of Giza secrets", "ancient Egyptian engineering", "pyramid building techniques", "modern technology and pyramids"]
readingTime: 9
ogImage: "/images/og-default.png"
---

![Hero Image — The Evidence Gap: Ancient Stones, Missing Records](/images/articles/why-we-still-dont-know-how-pyramids-were-built/main.png)

The enduring mystery of the pyramids has generated aliens, Atlantis...
```

**Images copied to:** `public/images/articles/why-we-still-dont-know-how-pyramids-were-built/`
```
main.png
content_1.png
content_2.png
```

---

## 9. Quick Reference: Agent Command

```bash
# The supply chain agent reads:
#   1. plan/chosen_plan.json  → title, subtitle, style
#   2. seo/seo_report.json   → seoTitle, seoDescription, keywords, tags, excerpt
#   3. state.json             → style preference
#   4. final/article_with_images.md → article body
#   5. images/*               → article images
#
# And produces:
#   1. content/articles/<slug>.mdx          → article with frontmatter
#   2. public/images/articles/<slug>/*      → copied images
```
