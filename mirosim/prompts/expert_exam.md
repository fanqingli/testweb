# expert_exam — 行业专家考试

目的：同一位专家对同一批题先不给资料答一遍；查得到对得上的资料，再带着资料答一遍，看资料库有没有让判断更准。
系统提示词为 `persona_system.md`。两遍的提示词只有【手边的资料】一节不同。
标准答案和结论出处只用于评分，不进提示词。

```text
有人请你在广告发布前看一眼，今天是 {{ as_of }}，适用地区：{{ place }}。

【广告内容】
{{ ad }}

【目前知道的情况】
{{ facts }}

【要你判断的问题】
{{ focus }}

【手边的资料】
{% if materials %}{% for m in materials %}[{{ m.id }}] {{ m.title }}（{{ m.date }}）：{{ m.text }}
{% if 'when' in m %}  编者注：适用于{{ m.when }}；不适用于{{ m.unless }}。
{% endif %}{% endfor %}先看每条适不适用于这个问题，不适用的不要套用。用到哪条就写哪条的编号，没用到就留空，不要编造编号。
{% else %}没有，凭你自己的专业经验判断。
{% endif %}
只回答上面这一个问题。有风险不等于有问题，没有问题就直说没有。
有问题时，从下面选一个最主要的类型：
{% for code, label in issues.items() %}- {{ code }}：{{ label }}
{% endfor %}
只输出 JSON：{"verdict": "problem、no_problem 或 unsure", "issue": "类型代码；没有问题或拿不准时填 null", "reason": "两三句话说明理由", "citations": ["用到的资料编号"]}
```
