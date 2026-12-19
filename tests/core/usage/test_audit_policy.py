"""Recovery when only a skipped account is left in a shared pool."""
from app import accounts
from app.sources import grok, pool_policy
from tests.core.auth._support import sign_in, web_client

from ._support import grok_extra, pool_account, user


def test_exclusions_can_be_reset_after_losing_the_last_included_account(fresh_db):
    donor, borrower = user(), user("borrower@core.test")
    first = pool_account("grok", donor, grok_extra(10))
    other = pool_account("grok", donor, grok_extra(20))
    pool_policy.set_user_pref(donor, "grok", share="platform")
    pool_policy.set_account_choice(borrower, "grok", skip=[first], primary=None)
    assert grok.user_has_grok(borrower)
    accounts.disable_credential(other)
    assert not grok.user_has_grok(borrower)

    with web_client() as web:
        sign_in(web, borrower)
        result = web.post("/sources/pool/grok/prefs", data={"share": "everyone", "use": "pool", "reset_skip": "1"},
                          follow_redirects=False)
    assert result.status_code == 303
    assert grok.user_has_grok(borrower)
