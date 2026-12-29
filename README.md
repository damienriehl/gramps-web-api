# Gramps Web API

This is the repository for **Gramps Web API**, a Python REST API for [Gramps](https://gramps-project.org).

It allows to query and manipulate a [Gramps](https://gramps-project.org) family tree database via the web.

Gramps Web API is the backend of [Gramps Web](https://www.grampsweb.org/), a genealogy web app based on Gramps, but can also be used as backend for other tools.

## More information

- API documentation for Gramps Web API: https://gramps-project.github.io/gramps-web-api/
- Developer documentation for Gramps Web API: https://www.grampsweb.org/development/backend/
- Documentation for Gramps Web: https://www.grampsweb.org

## Configuration

Set `GRAMPSWEB_JWT_ACCESS_TOKEN_EXPIRES` in the environment or
`JWT_ACCESS_TOKEN_EXPIRES` in the Python config file to control the access-token
lifetime. The default is 900 seconds and the minimum is 120 seconds. Use integer
seconds, a string containing integer seconds, or a `datetime.timedelta` in the
config file.

User session access and refresh tokens carry a `token_version` claim. Lowering
a user's role (including disabling their account) or changing their password
revokes those tokens on the next request. The API returns HTTP 401 for revoked
access tokens and HTTP 403 for revoked refresh tokens, with the JSON message
`Token has been revoked`. Promotions and unchanged roles preserve the token
version when the password stays the same. Re-enabling the user keeps the old
tokens revoked. Access tokens issued without a `token_version` claim receive
HTTP 401 with `Token has been revoked`. This applies to existing welcome,
password reset, and email confirmation links too. Bootstrap tokens for creating
an owner or admin are exempt.

Access tokens exchanged from a persistent scoped token include a `scope` claim
with its scope name, such as `sync`.

`POST /api/transactions/?guard_references=true` checks for surviving references
after applying the replay and before committing. A surviving reference to a
deleted record, including a link added by the replay, rolls back the entire
replay and returns HTTP 409 with `external_reference: <ReferrerClass>`. The
guard applies to `undo=true` and runs synchronously even if `background=true`
is supplied. It defaults to false.

Username-addressed user updates, deletions, password changes, and welcome
emails require authentication and permission. They accept optional
`expected_id` (UUID), `expected_role` (integer), `expected_email` (string), and
`expected_person_handle` (string). Use an empty `expected_person_handle` to
require an unlinked account. The server checks all supplied values while
locking the account. For an authorized guarded request, a missing username
or a mismatch returns HTTP 409 with `expected state mismatch` before any
account change.

`POST /api/users/<user_name>/password/reset/trigger/` is anonymous and ignores
all four expected-state fields. The trigger uses the stored email address.
It returns an empty HTTP 201 for every accepted request. Delivery is unconfirmed.

Owners and admins can use `GET /api/users/-/mail/lost/` to see a site-wide
count and the latest failure time and category. The count covers up to 500
final delivery failures in the last 30 days. The existing user database
`configuration` table holds the timestamps and categories in one internal
row, which the configuration API hides.

## Related projects

- Gramps Web frontend repository: https://github.com/gramps-project/gramps-web
