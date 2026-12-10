"""Inject one-shot filesystem errors without replacing real filesystem behavior."""


class FailingFileOps:
    def __init__(self, real, *faults, after=None, skip_physical_fsync=False):
        self.real = real
        self.faults = list(faults)
        self.calls = []
        self.after = after
        self.skip_physical_fsync = skip_physical_fsync

    def __getattr__(self, action):
        operation = getattr(self.real, action)
        if action == "fsync" and self.skip_physical_fsync:

            def operation(*args, **kwargs):
                return None

        def run(*args, path, **kwargs):
            path = str(path)
            self.calls.append((action, path))
            if self.faults:
                name, suffix, *callback = self.faults[0]
                if action == name and path.endswith(suffix):
                    self.faults.pop(0)
                    if callback:
                        trigger = callback[0]
                        if isinstance(trigger, int) and trigger > 1:
                            self.faults.insert(0, (name, suffix, trigger - 1))
                            return operation(*args, path=path, **kwargs)
                        if callable(trigger):
                            trigger()
                    raise OSError(f"injected {name}: {suffix}")
            result = operation(*args, path=path, **kwargs)
            if self.after is not None:
                name, suffix, callback = self.after
                if action == name and path.endswith(suffix):
                    self.after = None
                    callback()
            return result

        return run
