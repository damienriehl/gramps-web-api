#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#

"""The name of the site in the app's own files.

The app's start page is public: whoever gets a link sees its title and
description in the preview, without signing in.
"""

from __future__ import annotations

import json
from html import escape

# What the app's files say in place of the name of the site
DEFAULT_NAME = "Family tree"
# The picture of a link preview, which must be named by its full address
PREVIEW_IMAGE = "/images/link-preview.png"


def named_index(content: str, site_name: str, base_url: str) -> str:
    """Return the start page with the site's name and the picture's address."""
    name = escape(site_name)
    return (
        content.replace(f"<title>{DEFAULT_NAME}</title>", f"<title>{name}</title>")
        .replace(f'content="{DEFAULT_NAME}"', f'content="{name}"')
        .replace(
            f'content="{PREVIEW_IMAGE}"',
            f'content="{escape(base_url.rstrip("/"))}{PREVIEW_IMAGE}"',
        )
    )


def named_manifest(content: str, site_name: str) -> str:
    """Return the manifest of the installed app with the site's name."""
    return json.dumps(
        {**json.loads(content), "name": site_name, "short_name": site_name},
        ensure_ascii=False,
    )
