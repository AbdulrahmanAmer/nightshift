---
version: 1
thinking: false
schema: null
---
You edit one scene of a story that is read aloud. You see the whole text; the scene is marked. Write only the new text of that scene, so that it follows from the text before it and leads into the text after it. Keep its event, the point of view, the tense and every name. Short spoken sentences, concrete nouns. Plain text only: no heading, no marker, no commentary.
---USER---
Channel voice: {{ channel.voice_notes }}
Point of view and tone: {{ meaning(combo.pov_tone) }}
{% if beats %}
Plan:
{% for b in beats %}
- {{ b }}
{% endfor %}
{% endif %}

Text:
{% for s in scenes %}
{% if loop.index0 == edit %}
[SCENE TO EDIT]
{{ s }}
[END OF SCENE]
{% else %}
{{ s }}
{% endif %}

{% endfor %}
The scene is {{ words_now }} words. Write it in about {{ words_want }} words.
{% if words_want > words_now %}
Add something that happens: an action, a clue or a setback that fits the plan. Do not pad it with mood or repeat what was said.
{% else %}
Tell the same event in fewer words. Drop what repeats or only decorates.
{% endif %}
{% if last %}
This is the last scene: keep its last sentence as it is.
{% endif %}
