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
config file. Shorter lifetimes reduce how long an already-issued access token can
be used after an account is disabled.

## Related projects

- Gramps Web frontend repository: https://github.com/gramps-project/gramps-web
