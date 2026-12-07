-- RESB -- reservation items. Where a repair ORDER shows up before any PR or PO.
--
-- A repair order is a reservation whose line for the faulty unit carries
-- movement type 543 (I8_REPAIR_RESERVATION_MOVEMENT_TYPE). Its BANFN/BNFPO
-- name the repair PR raised from it, and that is the key I08 follows: on the
-- 15-Oct-2026 extract 99.7% of the repair register traces back to a
-- reservation this way. The maintenance order (261/262) that took the unit off
-- the machine is a different reservation, with no key between the two.
--
-- Read for whether a repair PR is still open (phase 1, 27-Oct-2026): a PR
-- whose line here is deleted (XLOEK) or final-issued (KZEAR) is no longer a
-- repair anybody is waiting on. On the 15-Oct extract's 6,271 in-scope 543
-- lines on 80-series parts, 3,097 were deleted and 2,660 final-issued.
--
-- Nothing is filtered on here beyond scope: the movement type and both
-- indicators are settings, applied in Python where they can be unit-tested and
-- changed without a view rebuild.
--
-- AUFNR is exposed as "order" by the normalise layer -- a keyword everywhere --
-- so it is quoted, and kept out of the helpers (the staged inliner takes a bare
-- column only). The normalise layer has already stripped its leading zeros, so
-- an order-less line reads '' and becomes NULL here.
--
-- SCOPE: in-scope plants only -- see app/shared/plant_scope.py, which is the
-- one place the codes are written down. Filtered here rather than at render
-- time: a total computed over out-of-scope rows is wrong even when those rows
-- are never drawn. in_scope_plant() is generated from that module by views.py.
create or replace view v_resb as
select
    sap_key(reservation)                                 as rsnum,
    nullif(item_no_stock_transfer_reserv, '')            as rspos,
    sap_key(material)                                    as matnr,
    material                                             as matnr_raw,
    nullif(plant, '')                                    as werks,
    nullif(storage_location, '')                         as lgort,
    nullif(movement_type, '')                            as bwart,
    sap_key(purchase_requisition)                        as banfn,
    nullif(nullif(item_of_requisition, ''), '0')         as bnfpo,
    nullif("order", '')                                  as aufnr,
    nullif(item_deleted, '')                             as xloek,
    nullif(final_issue, '')                              as kzear,
    sap_date(requirement_date)                           as bdter,
    sap_num(requirement_quantity)                        as bdmng,
    nullif(base_unit_of_measure, '')                     as meins,
    sap_num(quantity_withdrawn)                          as enmng,
    nullif(text, '')                                     as sgtxt,
    -- When the reservation was created (2-Dec-2026). RESB.CRDAT, which SAP
    -- started sending with the 24-Nov export; it is RKPF-RSDAT for a manual
    -- reservation and the order's creation date for an order component, so it
    -- is "created", not a base date, and the screen says so. This is what
    -- fills the reservation stage's empty date slot, open since 19-Nov-2026 --
    -- RKPF itself is not in the feed and is not coming.
    --
    -- APPENDED AT THE END, and it has to stay that way: `create or replace
    -- view` can only add columns after the existing ones. See 21_v_ekpo.sql.
    sap_date(created_on)                                 as crdat,
    -- Who created it (7-Dec-2026). RESB.USNAM, added by SAP's December
    -- transport along with the user's own name (n_resb.created_by_name, which
    -- app.shared.sap_user_names turns into a user ID -> name map). The name is
    -- NOT taken here: that map also covers a user whose own reservation
    -- predates NAME_TEXT, and reading the column here would not.
    --
    -- This is the requester on a repair -- the person who wanted the unit off
    -- the machine. EBAN.ERNAM is only whoever keyed the PR in. A new purchase
    -- has no reservation, so it has neither this nor a reservation date.
    --
    -- APPENDED AT THE END, same rule as crdat above.
    nullif(created_by, '')                               as usnam,
    -- The goods recipient (7-Dec-2026): RESB.WEMPF, free text typed by whoever
    -- created the reservation -- a name, a user ID, a role or a place. The
    -- register's Requester on a repair raised directly in SAP; USNAM above is
    -- its Created by. APPENDED AT THE END, same rule as crdat above.
    nullif(goods_recipient, '')                          as wempf
from n_resb
where in_scope_plant(plant);
