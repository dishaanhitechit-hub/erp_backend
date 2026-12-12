"""
Budget sections — which P&L groups / sub-groups feed the Budget screen.

Set in the master (Group or Sub Group → "Budget section"). A CC belongs to
the section of its nearest flagged sub-group (walking up Sub Group 2 → 1 →
Sub Group), else of its P&L group. The CC's P&L placement is used: its P&L
group / sub-group when it is P&L-linked, else its own. Nothing here depends
on a name or a code, so renaming or re-coding a group, sub-group or CC — or
adding new CCs under a flagged sub-group — never breaks the budget.
"""

SECTIONS = {
    "direct_expenses":   "Direct Expenses",
    "project_overhead":  "Project Overhead",
    "employee_overhead": "Employee Overhead",
}


def clean_section(value):
    """'' / None → None; a known key (or its label) → key; else ValueError."""
    if value in (None, ""):
        return None
    v = str(value).strip()
    if v in SECTIONS:
        return v
    for key, label in SECTIONS.items():
        if v.lower() == label.lower():
            return key
    raise ValueError(f"Unknown budget section: {value}")


def section_label(key):
    return SECTIONS.get(key) if key else None


def section_resolver():
    """
    cc → section label (or None), plus cc → (P&L group name, sub-group name).
    Two queries (groups, sub-groups) per call; CCs are passed in by the caller.
    """
    from app.models.category_group import GroupMaster, SubGroupMaster
    groups = {g.id: g for g in GroupMaster.query.all()}
    subs = {s.id: s for s in SubGroupMaster.query.all()}

    def placement_ids(cc):
        if cc.pl_linked and (cc.pl_group_id or cc.pl_sub_group_id):
            return cc.pl_group_id, cc.pl_sub_group_id
        return cc.group_id, cc.sub_group_id

    def resolve(cc):
        grp_id, sg_id = placement_ids(cc)
        seen = set()
        while sg_id and sg_id in subs and sg_id not in seen:
            seen.add(sg_id)
            sg = subs[sg_id]
            if sg.budget_section and (sg.status or "Active") == "Active":
                return section_label(sg.budget_section)
            sg_id = sg.parent_id
        g = groups.get(grp_id)
        if g is not None and g.budget_section and (g.status or "Active") == "Active":
            return section_label(g.budget_section)
        return None

    def placement(cc):
        grp_id, sg_id = placement_ids(cc)
        g, sg = groups.get(grp_id), subs.get(sg_id)
        return (g.group_name if g else None), (sg.sub_group_name if sg else None)

    return resolve, placement
