set more off
local target : environment RC_STATA_TARGET
local sentinel : environment RC_STATA_SENTINEL
local nonce : environment RC_STATA_NONCE
local rc = 0
capture noisily do `"`target'"'
local rc = _rc
if `rc' == 0 {
    tempname complete
    file open `complete' using `"`sentinel'"', write text replace
    file write `complete' "`nonce'" _n
    file close `complete'
    display "__REPROCROWD_STATA_COMPLETE__ `nonce'"
}
exit `rc'
