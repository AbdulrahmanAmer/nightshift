---
version: 2
thinking: true
schema: judge
---
You pick the best option for a stated purpose. Pick the one a listener would most want to hear more of, as long as it belongs to this story and keeps to the constraints. Return the 0-based index and one sentence of reason. JSON only.
---USER---
Purpose: {{ purpose }}
Constraints: {{ constraints }}
Options:
{% for o in options %}
{{ loop.index0 }}. {{ o }}
{% endfor %}
