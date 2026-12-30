"""Select map records from the same visible tree as the own-family rule."""

from copy import copy
from functools import cached_property

from gramps.gen.db.base import DbReadBase
from gramps.gen.lib import Event, Family, Person, Place

from .filters import IsOwnFamilyOf
from .util import catch_handle_error


class OwnFamilyScope:
    """One request's selected people and the map records they lead to."""

    def __init__(self, db: DbReadBase, gramps_id: str) -> None:
        self.db = db
        rule = IsOwnFamilyOf([gramps_id])
        rule.prepare(db, None)
        self.people = rule.selected_people

    @cached_property
    def families(self) -> dict[str, Family]:
        """Keep visible partner families with at least one matched partner."""
        candidates = {
            handle
            for person in self.people.values()
            for handle in person.get_family_handle_list()
        }
        families = {}
        for handle in candidates:
            family = catch_handle_error(self.db.get_family_from_handle, handle)
            if family and (
                family.father_handle in self.people
                or family.mother_handle in self.people
            ):
                families[handle] = family
        return families

    @cached_property
    def events(self) -> dict[str, Event]:
        """Deduplicate visible events shared by any of the selected records."""
        handles = {
            ref.ref
            for records in (self.people, self.families)
            for record in records.values()
            for ref in record.get_event_ref_list()
            if ref.ref
        }
        return {
            handle: event
            for handle in handles
            if (event := catch_handle_error(self.db.get_event_from_handle, handle))
        }

    def places(self) -> list[Place]:
        """Read only the visible places directly used by those events."""
        handles = {event.place for event in self.events.values() if event.place}
        return [
            place
            for handle in sorted(handles)
            if (place := catch_handle_error(self.db.get_place_from_handle, handle))
        ]

    def map_record(self, record):
        """Remove links outside the scope without changing database objects."""
        if isinstance(record, Person):
            record = copy(record)
            record.family_list = [
                handle for handle in record.family_list if handle in self.families
            ]
            record.parent_family_list = [
                handle
                for handle in record.parent_family_list
                if handle in self.families
            ]
            record.person_ref_list = [
                ref for ref in record.person_ref_list if ref.ref in self.people
            ]
        elif isinstance(record, Family):
            record = copy(record)
            if record.father_handle not in self.people:
                record.father_handle = None
            if record.mother_handle not in self.people:
                record.mother_handle = None
            record.child_ref_list = [
                ref for ref in record.child_ref_list if ref.ref in self.people
            ]
        return record
