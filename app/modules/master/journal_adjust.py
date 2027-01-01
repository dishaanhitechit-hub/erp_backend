"""
"Journal adjust with": which accounts the journal offers first when it adjusts an invoice (TDS,
retention, hold, client deduction …). Set on a Group, a Sub Group or a CC code:

    'sales' | 'purchase' | 'both' | 'none' (not used)        empty = as its group says

A CC's own setting wins, then its nearest Sub Group, then its Group. So every CC added later under a
marked group is offered without touching the program, and renaming or moving a group changes nothing.
"""

VALUES = ("sales", "purchase", "both", "none")


def clean(value):
    return value if value in VALUES else None


def inherited(sub_group, group):
    """Setting that comes from above: nearest marked sub group, else the group."""
    node = sub_group
    while node is not None:
        if node.adjust_with:
            return node.adjust_with
        node = node.parent
    return group.adjust_with if group else None


def effective(cc):
    """'sales' | 'purchase' | 'both' | None for one CC code."""
    value = cc.adjust_with or inherited(cc.sub_group, cc.group)
    return None if value == "none" else value
