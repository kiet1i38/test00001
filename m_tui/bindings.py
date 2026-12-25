"""Explicit bindings for existing widget callbacks and direct clients."""

from operator import attrgetter


def binding(path: str, name: str) -> property:
    owner = attrgetter(path)
    return property(
        attrgetter(f"{path}.{name}"),
        lambda instance, value: setattr(owner(instance), name, value),
        lambda instance: delattr(owner(instance), name),
    )
