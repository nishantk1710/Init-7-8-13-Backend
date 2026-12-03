-- EKPO -- purchase order item. Item category (PSTYP) lives here.
--
-- PSTYP is deliberately exposed as a plain column and NOT filtered in this
-- view. The repair-PO predicate belongs in Python (ruling 5.2): SAP's OData
-- service accepts a $filter on Pstyp, answers HTTP 200 and ignores it, so the
-- rule has to live somewhere that survives cutover and can be unit-tested --
-- a view is not that place even now that item category 3 is SAP-confirmed
-- (15-Oct-2026) rather than a proposal.
--
-- SCOPE: in-scope plants only -- see app/shared/plant_scope.py, which is the
-- one place the codes are written down. Filtered here rather than at render
-- time: a total computed over out-of-scope rows is wrong even when those rows
-- are never drawn. in_scope_plant() is generated from that module by views.py.
create or replace view v_ekpo as
select
    sap_key(purchasing_document)       as ebeln,
    purchasing_document                as ebeln_raw,
    nullif(item, '')                   as ebelp,
    sap_key(material)                  as matnr,
    material                           as matnr_raw,
    nullif(plant, '')                  as werks,
    nullif(storage_location, '')       as lgort,
    nullif(item_category, '')          as pstyp,
    nullif(short_text, '')             as txz01,
    sap_num(order_quantity)            as menge,
    nullif(base_unit_of_measure, '')   as meins,
    sap_num(net_order_price)           as netpr,
    nullif(delivery_completed, '')     as elikz,
    nullif(purchase_requisition, '')   as banfn,
    nullif(item_of_requisition, '')    as bnfpo,
    nullif(deletion_indicator, '')     as loekz,
    nullif(material_type, '')          as mtart,
    -- ERDAT. The line's own creation date, and the reason the register can
    -- report daysOpen for every repair line: it is populated on all 1,225 of
    -- them, while EKKO -- the obvious source for a PO date -- has no header at
    -- all for 455. Per-line, so it is also more precise than a header date on
    -- a PO carrying several lines raised on different days.
    sap_date(creation_date)            as erdat,
    sap_date(last_changed_on)          as aedat,
    -- AFNAM. The requisitioner, and the only person-shaped field on a repair
    -- line: populated on all 1,225 of them, 27 distinct values. It is a code,
    -- not a name -- no person directory was delivered -- so it is served as a
    -- code, the same treatment an unnamed vendor gets. A code is a fact; an
    -- invented name is not. W5.3's declaration queue needs it for `requester`.
    --
    -- APPENDED AT THE END, and it has to stay that way. `create or replace
    -- view` can only add columns after the existing ones -- inserting one in
    -- the middle fails with "cannot change name of view column". A new column
    -- goes here, at the bottom, or the views stop being replaceable in place
    -- and every deploy needs a drop first.
    nullif(requisitioner, '')          as afnam,
    -- PEINH, the price unit: NETPR is the price for THIS MANY units, not for
    -- one (2-Dec-2026). Exposed so the register can divide and compare like
    -- with like -- MBEW's side has always been divided (new_item_price
    -- .unit_price), and the repair side had not been, so a PO priced per 10
    -- read as ten times too dear against the new price.
    --
    -- It bites almost nothing today: 5,872 of 5,874 in-scope 80-series repair
    -- PO lines carry PEINH=1. It is wired anyway, because the two lines that
    -- do not are wrong now and the asymmetry is a trap for whoever prices
    -- something per 100 later.
    sap_num(price_unit)                as peinh
from n_ekpo
where in_scope_plant(plant);
