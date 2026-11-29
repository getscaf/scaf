from collections.abc import Mapping, Sequence

from .copier_render import ChildRender


def build_parent_context(
    children: Sequence[ChildRender], required_paths: Sequence[str]
) -> Mapping[str, object]:
    return {
        "scaf": {
            "children": {
                child.name: {
                    "paths": sorted(child.files),
                    "text": {
                        path: child.files[path].text
                        for path in child.context_paths
                        if child.files[path].kind == "text"
                    },
                }
                for child in children
            },
            "compose": {"required_paths": list(required_paths)},
        }
    }
