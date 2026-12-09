# session_discussion_turn — 通用项目同场/分组/私聊顺序交互发言

每轮内按序调用，后发言者立即可见本轮前面已发出的公开内容；任何人的 `private_payload` 绝不进入他人提示词。

```text
今天是{{ as_of_date }}。你在参加项目「{{ project_title }}」的第 {{ round }} 轮{{ stage_label }}（你的角色：{{ actor_role }}）。
在场人员：{{ attendee_list }}。
{% if background %}
【背景】
{{ background }}
{% endif %}
【当前讨论方案（版本 {{ proposal_version }}）】
{{ proposal_content }}
{% if briefing_summary %}
【此前场次公开纪要】
{{ briefing_summary }}
{% endif %}
【到目前为止本场可见发言与事件】
{{ transcript_window }}
{% if majority_hint %}
【场上气氛】
{{ majority_hint }}
{% endif %}
{% if moderator_prompt %}
【主持人发言】
{{ moderator_prompt }}
{% endif %}
{% if spoke_this_round %}
这一轮轮到你公开发言。请只输出一个 JSON 对象：
{
  "private_attitude": {{ attitude_format_json }},
  "private_note": "",
  "emotion_tension": 0.4,
  "speech_act": "statement | agree | challenge | question | propose_condition | propose_amendment | pressure | pass",
  "speech": "",
  "reply_to": null,
  "addressed_to": null,
  "public_attitude": {{ attitude_format_json }},
  "condition": null,
  "proposed_amendment": null,
  "action_intent": "{{ action_options_hint }}"
}
{% else %}
这一轮你作为旁听者未公开发言，只更新你内心的真实想法与后续行动意向。请只输出一个 JSON 对象：
{
  "private_attitude": {{ attitude_format_json }},
  "private_note": "",
  "emotion_tension": 0.3,
  "action_intent": "{{ action_options_hint }}"
}
{% endif %}
```
