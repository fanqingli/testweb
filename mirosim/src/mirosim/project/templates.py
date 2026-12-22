"""场景只提供建项默认值，不调度场次。"""

TEMPLATES = {
    "policy": {
        "label": "政策听证",
        "proposal": "拟调整配送时限，恶劣天气超时免罚，争议订单可申诉。",
        "resolution": "collect_only",
        "stages": ["panel", "discussion", "inject", "discussion", "briefing", "diffusion"],
    },
    "brand": {
        "label": "品牌新品共创",
        "proposal": "同价新品：A 轻便装、B 家庭装、C 环保补充装。请选择偏好的概念或均不选。",
        "resolution": "individual_choice",
        "attitude_spec": {"kind": "choice_among_options", "options": ["A", "B", "C", "均不选"]},
        "action_options": ["buy", "try", "watch", "skip"],
        "say_do_rule": {"attitudes": ["A", "B", "C"], "gap_actions": ["watch", "skip"]},
        "stages": ["panel", "breakout", "decision"],
    },
    "crisis": {
        "label": "危机舆情",
        "proposal": "某品牌收到质量投诉，事实待查。按 1（不信任）至 5（信任）评价品牌。",
        "resolution": "individual_choice",
        "attitude_spec": {"kind": "likert_scale", "min": 1, "max": 5, "unit": "信任度"},
        "action_options": ["verify", "share", "watch", "avoid"],
        "say_do_rule": {"attitude_min": 4, "gap_actions": ["avoid"]},
        "stages": ["panel", "diffusion", "inject", "diffusion", "panel"],
    },
}
