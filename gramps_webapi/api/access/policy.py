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

"""What a user may see."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Collection

from ...auth.const import PERM_EDIT_OBJ, PERM_VIEW_PRIVATE
from .birth_date_gate import BirthDateReader, KnownDeaths, TypedBirths, current_year
from .sanitize import RawData


@dataclass(frozen=True)
class AccessPolicy:
    """Which objects of a tree a user may see.

    An object is visible if it isn't private, or if the user may view private
    objects. Private secondary objects (names, attributes, references, ...)
    are removed for users who may not view private objects.

    With `referenced_only`, an object other than a person is also hidden unless
    a visible person leads to it. A place, source or tag that only private
    records use says something about them, even if nobody marked it private.

    Without `full_birth_dates`, living people's birth dates have no day. This is about
    the content of records, not about which records there are. See `birth_date_gate`.
    """

    view_private: bool
    referenced_only: bool = False
    full_birth_dates: bool = False
    # After how many years without a recorded death nobody counts as living. None: never.
    living_years: int | None = None
    # names of more event types that count as a birth
    birth_types: tuple[str, ...] = ()
    # which deaths and births count that came through the companion
    deaths: KnownDeaths = KnownDeaths()
    # who reads, if somebody has confirmed that. Only for policies with shortened dates.
    reader: BirthDateReader | None = None
    # births whose day the reader typed, whether or not anybody has confirmed who it is
    typed: TypedBirths | None = None

    @classmethod
    def everything(cls) -> AccessPolicy:
        """The policy of the server's own work, such as the index, backups and writes."""
        return cls(view_private=True, full_birth_dates=True)

    @classmethod
    def from_permissions(cls, permissions: Collection[str]) -> AccessPolicy:
        """Return the policy for a user with these permissions."""
        view_private = PERM_VIEW_PRIVATE in permissions
        return cls(
            view_private=view_private,
            referenced_only=not view_private,
            full_birth_dates=PERM_EDIT_OBJ in permissions,
        )

    @property
    def sees_everything(self) -> bool:
        """Whether no record is hidden from the user. Birth dates may still be short."""
        return self.view_private

    @property
    def is_unlimited(self) -> bool:
        """Whether the user reads the tree exactly as it is stored."""
        return self.view_private and self.full_birth_dates

    def is_visible(self, data: RawData) -> bool:
        """Whether a primary object, given as raw data, is visible on its own."""
        return self.view_private or not data.get("private")

    def sql_condition(self) -> str:
        """SQL condition that is true for visible rows of a primary object table.

        Uses the `private` secondary column, which Gramps keeps in sync with
        `json_data`, so no JSON has to be parsed.
        """
        if self.view_private:
            return "1 = 1"
        return "private = 0"

    def cache_key(self, with_reader: bool = True) -> str:
        """Part of cache keys for responses that depend on the policy.

        Without the reader, only for responses in which no birth date can occur.
        """
        key = f"{int(self.view_private)}{'r' if self.referenced_only else ''}"
        if self.full_birth_dates:
            return f"{key}:full"
        # the living rule moves on with each year
        rule = (
            f"{self.living_years}:{current_year()}:{','.join(self.birth_types)}"
            f":{self.deaths.cache_key()}"
        )
        reader = self.reader.cache_key() if self.reader and with_reader else ""
        typed = self.typed.cache_key() if self.typed and with_reader else ""
        return f"{key}:month-2:{rule}:{reader}:{typed}"
