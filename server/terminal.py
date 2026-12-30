import sys
import threading


class TerminalOutput:
    """Keep live progress output as the final terminal line."""

    def __init__(self, wrapped):
        self.wrapped = wrapped
        self._lock = threading.RLock()
        self._progress_active = False
        self._progress_text = None
        self._normal_pending = False

    def write(self, data):
        if not isinstance(data, str):
            return self.wrapped.write(data)

        with self._lock:
            has_carriage_return = "\r" in data
            has_newline = "\n" in data

            if has_carriage_return:
                self.wrapped.write(data)

                if has_newline:
                    self._progress_active = False
                    self._progress_text = None
                    self._normal_pending = False
                else:
                    self._progress_active = True
                    self._progress_text = data[data.rfind("\r") + 1:]
                    self._normal_pending = False
                return len(data)

            if has_newline:
                if self._normal_pending and self._progress_active and self._progress_text:
                    self.wrapped.write(data)
                    self.wrapped.write("\r" + self._progress_text)
                    self._normal_pending = False
                elif self._progress_active and not self._normal_pending:
                    self.wrapped.write(data)
                    self._progress_active = False
                    self._progress_text = None
                else:
                    self.wrapped.write(data)
                return len(data)

            if data:
                if self._progress_active:
                    self.wrapped.write("\r\033[2K")
                    self.wrapped.write(data)
                    self._normal_pending = True
                else:
                    self.wrapped.write(data)
            return len(data)

    def flush(self):
        with self._lock:
            self.wrapped.flush()

    def isatty(self):
        return self.wrapped.isatty()

    def fileno(self):
        return self.wrapped.fileno()

    @property
    def encoding(self):
        return getattr(self.wrapped, "encoding", None)

    @property
    def errors(self):
        return getattr(self.wrapped, "errors", None)

    def writable(self):
        return True


_terminal_output = None


def install_terminal_output():
    global _terminal_output
    if isinstance(sys.stdout, TerminalOutput):
        _terminal_output = sys.stdout
        return sys.stdout

    _terminal_output = TerminalOutput(sys.stdout)
    sys.stdout = _terminal_output
    return sys.stdout
