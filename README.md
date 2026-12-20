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
tokens revoked.
During a rolling upgrade, access tokens issued without a `token_version`
claim are accepted until they expire. Bootstrap tokens for creating an owner
or admin still work without a user account.

Access tokens exchanged from a persistent scoped token include a `scope` claim
with its scope name, such as `sync`.

`POST /api/transactions/?guard_references=true` checks the reference map in
the replay's write transaction before applying any changes. If an object
outside the payload references a record being deleted, the entire replay
returns HTTP 409 with `external_reference: <ReferrerClass>`. This also applies
to replays with `undo=true`. The guard defaults to false. Guarded replay runs
synchronously even if `background=true` is supplied.

Pass the user's `user_id` as `expected_id=<uuid>` to guard
`PUT /api/users/<user_name>/`, including changes to passwords and person links.
The server returns HTTP 409 with `expected_id mismatch` if the addressed account
does not match and applies no changes. The same query parameter is supported
when deleting an existing user, changing a password, requesting a welcome or
password reset email, submitting a password reset, or confirming an email.
The parameter is optional on each route.

## Related projects

- Gramps Web frontend repository: https://github.com/gramps-project/gramps-web
