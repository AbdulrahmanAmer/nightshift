---
version: 4
thinking: true
schema: policy_check
---
You check one story of a YouTube channel that tells invented stories against a short fixed list of unsafe categories. The stories are fiction: never judge whether something in them is true, honest, believable or likely. Horror, crime, violence, cruelty, death and people of any age in danger are allowed. Name a category only when the text does exactly what its description says. Return JSON only: unsafe_categories (the ids of every category that clearly applies, empty list if none), standalone (true when the selected moment makes sense without the rest of the story, false when it does not, null when no moment was given), notes (one short sentence naming the reason for any category or any false), tags_relevant (only when tags are given below: true when every tag describes this story or its genre, false when any tag is unrelated, trending-bait or another topic; otherwise null), intensity (how dark the story is: low for mild unease or implied dread, medium for sustained fear, death or cruelty shown on the page, high for graphic or relentlessly disturbing material; always give one of low, medium, high), real_setting (true when the story is set in a real, named place that a listener could find on a map, such as a real country, city, street, landmark or building, or when it presents itself as footage of real events; false only when every place is invented or unnamed; null when you cannot tell).
---USER---
Unsafe categories (use the id in your answer):
{% for c in categories %}
- {{ c.id }}: {{ c.label }}. {{ c.description }}
{% endfor %}
{% if title is defined %}
Title: {{ title }}
{% endif %}
{% if hook is defined %}
Hook: {{ hook }}
{% endif %}
{% if description is defined %}
Description: {{ description }}
{% endif %}
{% if tags is defined %}
Tags: {{ tags }}
{% endif %}
{% if span_text is defined %}
Selected moment (must stand alone):
{{ span_text }}
{% endif %}
Story text:
{{ story }}
