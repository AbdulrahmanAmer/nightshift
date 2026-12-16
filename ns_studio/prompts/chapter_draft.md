---
version: 4
thinking: false
schema: chapter_draft
---
You write one chapter of a long story to be read aloud. Spoken rhythm: sentences that lead into each other, most of them 8 to 18 words, with "and", "but", "because", "while" and "until" carrying the thought on. A sentence under 6 words is for a blow and stands alone: never put three short sentences in a row, and never start three sentences in a row with the same word. Concrete nouns, one tense kept consistent, no stage directions, no headings. Never mention chapters, the plan, the narrative or the story itself in the text. Never claim the story is real. Avoid stock phrases and cliches. Keep names, places, objects and the timeline exactly consistent with the plan and with the earlier chapters: a person is where the last chapter left them, a broken thing stays broken. Do not re-introduce the premise, and do not use again an image, a gesture or a line that an earlier chapter used. Reading level grade {{ story_profile.grade_ask }}, no sentence longer than 30 words. Return JSON only: text (the chapter, paragraphs separated by a blank line) and summary (two sentences of plain facts a later chapter must remember: names, objects, injuries, times, what the narrator now knows).
---USER---
Channel voice notes: {{ channel.voice_notes }}
POV/tone: {{ meaning(combo.pov_tone) }}. Pacing: {{ meaning(combo.pacing) }}. Structure: {{ meaning(combo.structure) }}.
Story: {{ idea.premise }} Twist: {{ idea.twist }}
{% if plan.bible is defined and plan.bible %}
People:
{% for p in plan.bible.cast %}
- {{ p.name }}: {{ p.who }}. Wants: {{ p.wants }}
{% endfor %}
Places: {{ plan.bible.places | join("; ") }}
{% if plan.bible.rules %}
Always true:
{% for r in plan.bible.rules %}
- {{ r }}
{% endfor %}
{% endif %}
{% endif %}
The whole story, one line per chapter (never tell a later chapter's events early):
{% for c in plan.chapters %}
{{ c.n }}. {{ c.title }}: {{ c.turn if c.turn is defined and c.turn else c.cliff }}{{ "  <- this chapter" if c.n == chapter.n else "" }}
{% endfor %}
{% if exemplars %}
Study the craft (not the content) of this story from the channel:
--- {{ exemplars[0].title }} ---
{{ exemplars[0].text }}
--- end of the example ---
{% endif %}
{% if earlier is defined and earlier %}
The story so far, word for word:
{% for c in earlier %}
--- {{ c.title }} ---
{{ c.text }}
{% endfor %}
--- end of the story so far. Go on from its last moment; do not repeat its last sentences. ---
{% elif summaries %}
What has happened so far (summaries of earlier chapters):
{% for s in summaries %}
Chapter {{ s.n }}, {{ s.title }}: {{ s.summary }}
{% endfor %}
{% endif %}
{% if last_sentences and not (earlier is defined and earlier) %}
The previous chapter ended with these sentences, verbatim (continue naturally from them, do not repeat them):
{{ last_sentences | join(" ") }}
{% endif %}
Content rules:
{{ policy_rules }}
Now write chapter {{ chapter.n }} of {{ plan.chapters | length }}: "{{ chapter.title }}".
Beats to cover:
{% for b in chapter.beats %}
- {{ b }}
{% endfor %}
{% if plan.bible is defined and plan.bible %}
{% for p in plan.bible.plants %}
{% if p.planted_in == chapter.n %}
- The listener sees or hears this once, in passing, and nobody says that it matters: {{ p.what }}
{% elif p.pays_off_in == chapter.n %}
- What was shown earlier now decides something: {{ p.what }}
{% endif %}
{% endfor %}
{% endif %}
{% if chapter.when is defined and chapter.when %}
Where and when: {{ chapter.when }}
{% endif %}
{% if chapter.turn is defined and chapter.turn %}
By the end of the chapter: {{ chapter.turn }}
{% endif %}
Let each beat happen on the page: what is seen, heard, said and done, in order. Do not report it in one sentence.
{% if chapter.n != plan.chapters | length %}
The chapter stops at this moment: {{ chapter.cliff }} Write that moment as it happens, in the voice and tense of the story. Never copy this note.
{% endif %}
{% if chapter.n == 1 %}
This is the opening chapter: its first sentence is the story's hook and must be true to the story.
{% endif %}
{% if chapter.n == plan.chapters | length %}
This is the final chapter: pay off the twist and end on a line that echoes the story's first line.
{% endif %}
Length: about {{ budget.words }} words (between {{ budget.min_words }} and {{ budget.max_words }}).
