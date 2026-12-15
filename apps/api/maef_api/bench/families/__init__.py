from .base import TaskFamily, Variant
from .bowling import Bowling
from .demo import Demo
from .settings import Settings

FAMILIES: dict[str, TaskFamily] = {"bowling": Bowling(), "demo": Demo(), "settings": Settings()}

__all__ = ["FAMILIES", "TaskFamily", "Variant"]
