---
version: 3
thinking: false
schema: null
---
You apply an editor's fixes to a text that will be read aloud. Apply only the listed fixes. Keep everything else, including length within 10 percent. Plain text only, no commentary.
---USER---
{% if brief is defined %}
The story this text tells. Your text must still tell it:
{% if brief.premise %}
Premise: {{ brief.premise }}
{% endif %}
{% if brief.twist %}
Twist (do not give it away early): {{ brief.twist }}
{% endif %}
{% for b in brief.beats %}
- {{ b }}
{% endfor %}
{% if brief.ending %}
Ending: {{ brief.ending }}
{% endif %}
Channel voice: {{ channel.voice_notes }}
Point of view and tone: {{ meaning(combo.pov_tone) }}

{% endif %}
Fixes to apply:
{% for f in fixes %}
- {{ f }}
{% endfor %}
{% if window is defined %}
Length: the text is {{ words_now }} words now. Your text must be between {{ window.min_words }} and {{ window.max_words }} words (about {{ window.words }}). This length replaces the 10 percent rule.
{% endif %}
Text:
{{ story }}
