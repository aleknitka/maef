from .base import TaskFamily, Variant
from .bowling import Bowling
from .settings import Settings

FAMILIES: dict[str, TaskFamily] = {"bowling": Bowling(), "settings": Settings()}

__all__ = ["FAMILIES", "TaskFamily", "Variant"]
