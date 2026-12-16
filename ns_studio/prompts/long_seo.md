---
version: 2
thinking: false
schema: long_seo
---
You write YouTube metadata for one long original narrated fiction video. Titles describe what the story delivers without spoiling its turn; the title promise must be paid off in the first 30 seconds. Never "true story", "real", "happened to me", never "Part" followed by a number. Descriptions are honest: two or three short summary lines with no spoilers past chapter one. Tags are relevant words and phrases only, never trending topics or other channels. Return JSON only.
---USER---
Title shape: {{ {"question": "a question the story answers", "statement_twist": "a plain statement with an odd turn", "i_never": "a first-person line about what the narrator never did again or should never have done", "number_hook": "a line built around one number from the story", "warning": "a warning to the listener"}.get(combo.title_formula, combo.title_formula | replace("_", " ")) }}.
The channel's keyword: {{ primary_keyword }}. When it fits this story, use it early in every title; when it does not, leave it out of the title, the tags and the hashtags.
Working title: {{ working_title }}
Chapters:
{% for c in chapters %}
{{ c.n }}. {{ c.title }}: {{ c.summary }}
{% endfor %}
How the story opens:
{{ opening }}
Return titles (5 different candidates, each at most 70 characters), description (2-3 honest summary lines, no chapter list, no hashtags, no "Original fiction." line; the system adds those), tags (10-20, each 1-4 words, total under 450 characters), hashtags (3-5, never #Shorts), keywords (3-6), and chapter_titles ({{ chapters | length }} entries: n and a title of at most 5 words, which may refine the chapter titles above).
