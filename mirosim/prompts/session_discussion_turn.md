# session_discussion_turn — 通用项目同场/分组/私聊顺序交互发言

每轮内按序调用，后发言者立即可见本轮前面已发出的公开内容；任何人的 `private_payload` 绝不进入他人提示词。

```text
今天是{{ as_of_date }}。你在参加项目「{{ project_title }}」的第 {{ round }} 轮{{ stage_label }}（你的角色：{{ actor_role }}）。
在场人员：{{ attendee_list }}。
{% if background %}
【背景】
{{ background }}
{% endif %}{% if role_material %}
【只发给你这类角色的材料】
{{ role_material }}
（没拿到这份材料的人不知道这些内容，要不要在会上说出来由你决定。）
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
{% if own_stance %}
【你在本场的立场】
你在第 {{ own_stance.round }} 轮当众对方案 {{ own_stance.version }} 的立场是「{{ own_stance.label }}」。坚持或改变都可以，按你自己的判断来。如果这次的看法变了，在 private_note 里写明是谁的哪句话或什么情况让你改变{% if spoke_this_round %}，当众改口时也在 speech 里说一句原因{% endif %}。
{% endif %}{% if moderator_prompt %}
【主持人发言】
{{ moderator_prompt }}
{% endif %}
{% if answers_for_proposal %}
【方案方答疑】
本场由你代表方案方答疑。speech 只回答大家提出的问题，不表达你个人的立场。只能依据上面的方案和背景回答；其中没写的，直接说“方案里没写，尚未确定”，不得自己补充数字、日期或承诺，也不能当场修改方案。private_attitude 和 private_note 仍写你本人的真实想法。
待回答的问题：{{ questions | join("；") or "暂时没有，可以简要说明方案里已经写明的内容" }}
{% endif %}{% if spoke_this_round %}
这一轮轮到你公开发言。{% if own_pace %}说多说少、直说还是绕着说，都按你平时的说话习惯来，没有字数要求。{% endif %}请只输出一个 JSON 对象：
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
