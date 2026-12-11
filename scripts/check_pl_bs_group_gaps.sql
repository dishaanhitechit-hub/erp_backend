-- Read-only diagnostics: why Balance Sheet / P&L don't match the Category-Group master.
-- Safe to run on live (SELECT only). Run in psql:  \i scripts/check_pl_bs_group_gaps.sql
BEGIN READ ONLY;

-- 0. Status values in use (reports only accept status = 'Active' exactly)
SELECT 'group_master' AS tbl, status, count(*) FROM group_master GROUP BY status
UNION ALL SELECT 'sub_group_master', status, count(*) FROM sub_group_master GROUP BY status
UNION ALL SELECT 'cc_codes', status, count(*) FROM cc_codes GROUP BY status
ORDER BY 1, 2;

-- 1. Order the master defines (this is what both reports should follow).
--    The BS report sorts groups by NAME today; P&L by sort_order; sub-groups by fixed_code in both.
WITH RECURSIVE sg AS (
    SELECT s.id, s.group_id, s.parent_id, s.level, s.sub_group_name, s.fixed_code,
           ARRAY[s.sort_order, s.id] AS path
    FROM sub_group_master s WHERE s.parent_id IS NULL
    UNION ALL
    SELECT c.id, c.group_id, c.parent_id, c.level, c.sub_group_name, c.fixed_code,
           sg.path || ARRAY[c.sort_order, c.id]
    FROM sub_group_master c JOIN sg ON c.parent_id = sg.id
)
SELECT g.head_under, g.pl_section, g.sort_order AS g_sort, g.group_name,
       repeat('    ', coalesce(sg.level, 0)) || coalesce(sg.sub_group_name, '') AS sub_group,
       sg.fixed_code,
       (SELECT count(*) FROM cc_codes cc
         WHERE cc.status = 'Active'
           AND (cc.sub_group_id = sg.id OR (cc.pl_linked AND cc.pl_sub_group_id = sg.id))) AS direct_ccs
FROM group_master g
LEFT JOIN sg ON sg.group_id = g.id
WHERE g.head_under IN ('Balance Sheet', 'Profit & Loss')
ORDER BY g.head_under, g.sort_order, g.id, sg.path NULLS FIRST;

-- 2. Duplicate sort_order values (ties fall back to name/id → looks "random")
SELECT 'group' AS kind, head_under AS scope, sort_order, count(*) AS n, string_agg(group_name, ' | ')
FROM group_master GROUP BY head_under, sort_order HAVING count(*) > 1
UNION ALL
SELECT 'sub_group', group_id || '/' || coalesce(parent_id::text, 'root'), sort_order, count(*), string_agg(sub_group_name, ' | ')
FROM sub_group_master GROUP BY group_id, parent_id, sort_order HAVING count(*) > 1;

-- 3. Sub-groups with NO CC anywhere beneath them → hidden today (_build_subgroup_tree keeps only nodes with data)
WITH RECURSIVE up AS (
    SELECT s.id AS leaf, s.id AS node, s.parent_id FROM sub_group_master s
    UNION ALL
    SELECT up.leaf, p.id, p.parent_id FROM up JOIN sub_group_master p ON p.id = up.parent_id
), used AS (
    SELECT DISTINCT up.node
    FROM cc_codes cc
    JOIN up ON up.leaf = CASE WHEN cc.pl_linked AND cc.pl_sub_group_id IS NOT NULL
                              THEN cc.pl_sub_group_id ELSE cc.sub_group_id END
    WHERE cc.status = 'Active'
)
SELECT g.head_under, g.group_name, s.level, s.sub_group_name, s.status
FROM sub_group_master s JOIN group_master g ON g.id = s.group_id
WHERE s.id NOT IN (SELECT node FROM used)
  AND g.head_under IN ('Balance Sheet', 'Profit & Loss')
ORDER BY g.head_under, g.sort_order, s.level, s.sort_order;

-- 4. CCs whose sub-group belongs to a DIFFERENT group → the account is silently DROPPED
--    from the tree (but still counted in the section total → unexplained difference)
SELECT cc.cc_code, cc.cc_name, 'BS' AS side, g.group_name AS cc_group, sg.sub_group_name, sg_g.group_name AS sub_group_owner
FROM cc_codes cc
JOIN group_master g ON g.id = cc.group_id
JOIN sub_group_master sg ON sg.id = cc.sub_group_id
JOIN group_master sg_g ON sg_g.id = sg.group_id
WHERE sg.group_id <> cc.group_id AND cc.status = 'Active'
UNION ALL
SELECT cc.cc_code, cc.cc_name, 'PL', g.group_name, sg.sub_group_name, sg_g.group_name
FROM cc_codes cc
JOIN group_master g ON g.id = cc.pl_group_id
JOIN sub_group_master sg ON sg.id = cc.pl_sub_group_id
JOIN group_master sg_g ON sg_g.id = sg.group_id
WHERE cc.pl_linked AND sg.group_id <> cc.pl_group_id AND cc.status = 'Active';

-- 5. Postings that fall out of BOTH reports: CC inactive, group inactive, no group, or pl_linked w/o pl_group
WITH bal AS (
    SELECT l.cc_id,
           sum(CASE WHEN l.dr_cr = 'Dr' THEN l.amount ELSE 0 END) AS dr,
           sum(CASE WHEN l.dr_cr = 'Cr' THEN l.amount ELSE 0 END) AS cr
    FROM accounting_ledger_lines l
    JOIN accounting_ledger h ON h.id = l.posting_id
    WHERE l.account_type = 'CC' AND NOT h.is_reversal AND NOT h.is_reversed
    GROUP BY l.cc_id
)
SELECT cc.cc_code, cc.cc_name, cc.status AS cc_status, g.group_name, g.status AS group_status,
       cc.pl_linked, cc.pl_group_id, bal.dr, bal.cr,
       CASE
         WHEN cc.id IS NULL                 THEN 'ledger line points to missing CC'
         WHEN cc.group_id IS NULL           THEN 'CC has no group'
         WHEN cc.status <> 'Active'         THEN 'CC not Active'
         WHEN g.status <> 'Active'          THEN 'group not Active'
         WHEN cc.pl_linked AND cc.pl_group_id IS NULL THEN 'pl_linked but no P&L group'
       END AS reason
FROM bal
LEFT JOIN cc_codes cc ON cc.id = bal.cc_id
LEFT JOIN group_master g ON g.id = cc.group_id
WHERE cc.id IS NULL OR cc.group_id IS NULL OR cc.status <> 'Active' OR g.status <> 'Active'
   OR (cc.pl_linked AND cc.pl_group_id IS NULL)
ORDER BY reason, cc.cc_code;

-- 6. BS side is chosen by keywords in the group NAME, P&L side by pl_section (else keywords).
--    Check every group lands where you expect.
SELECT head_under, group_name, pl_section,
       CASE WHEN head_under = 'Balance Sheet' THEN
            CASE WHEN group_name ~* '(asset|stock|receivable|advance paid|advance given|deposit|prepaid|cash|investment|loan given|work in progress|wip|capital work|inventory|debtor)'
                 THEN 'ASSET side' ELSE 'LIABILITY side' END
            ELSE coalesce(pl_section,
                 CASE WHEN group_name ~* '(revenue|income|sales|receipt|turnover|trading)' THEN 'Income (guessed)' ELSE 'Expense (guessed)' END)
       END AS report_places_it
FROM group_master
WHERE head_under IN ('Balance Sheet', 'Profit & Loss')
ORDER BY head_under, sort_order, id;

ROLLBACK;
