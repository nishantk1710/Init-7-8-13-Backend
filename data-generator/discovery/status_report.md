# VZI CPI OData status, 2026-12-08T09:45:07Z

Run mode: --out data-generator/discovery --label DEV --env-file .env --skip-probes --skip-profiles

Calls: 568  |  failures: 293  |  total elapsed: 156s

## Services
- ZMM_KPI02_ADD_SRV: reachable, 17 entity sets in $metadata.
- ZMM_KPI02_TAB_SRV: reachable, 11 entity sets in $metadata.
- ZMM_KPI02_GP_SRV: reachable, 3 entity sets in $metadata.

## Defects
- B1: /$count succeeded on every reachable set - the defect appears FIXED.
- F1: 7 of 238 tested properties silently ignore $filter. Previously 85 of 230.
- R1 (ReservationItemSet priority fix): 1 ignored propert(ies) - usnam

## Field exposure
- 2 FRS-required field(s) absent from the projection; 7 newly exposed since the FRS; 0 regression(s).

## Slowest calls (W8.1 performance baseline)
- 0.9s  /sap/opu/odata/sap/ZMM_KPI02_TAB_SRV/ReservationRequestItemSet  $filter=Apprbstat eq 'ZZ~NOPE'&$inlinecount=allpages&$top=1&$format=json
- 0.8s  /sap/opu/odata/sap/ZMM_KPI02_ADD_SRV/PurchaseRequisitionSet  $filter=frgco eq 'ZZ~NOPE'&$inlinecount=allpages&$top=1&$format=json
- 0.7s  /sap/opu/odata/sap/ZMM_KPI02_ADD_SRV/PurchaseOrderSet  $filter=frgc3 eq 'ZZ~NOPE'&$inlinecount=allpages&$top=1&$format=json
- 0.6s  /sap/opu/odata/sap/ZMM_KPI02_ADD_SRV/PurchaseRequisitionSet  $filter=frgsx eq 'ZZ~NOPE'&$inlinecount=allpages&$top=1&$format=json
- 0.6s  /sap/opu/odata/sap/ZMM_KPI02_ADD_SRV/PurchaseRequisitionSet  $filter=frgc3 eq 'ZZ~NOPE'&$inlinecount=allpages&$top=1&$format=json

## Confirmed defect register

- **B1**: /$count returns HTTP 500 on PurchaseRequisitionSet and GoodsMovementItemSet
- **F1**: 85 of 230 properties silently ignore $filter (impossible-value test returns the set total)
- **F3**: only eq and substringof are honoured; ne and gt/ge/lt/le on strings are not. startswith IS honoured -- the earlier probes failed because they passed an unpadded prefix. MATNR is ALPHA-converted, so '80' matches nothing while '0000000080' returns a count. SAP confirmed the same in SE11/SE16N.
- **F4**: $skip without $orderby produces duplicate and missing rows across pages
- **R1**: ReservationItemSet: ignored $filter property flagged to NTT as the priority fix
- **R2**: ReservationItemSet returns exactly 1,000 rows against 105,848 in the extract (suspected page cap)
