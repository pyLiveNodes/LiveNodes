from .utils.reportable import Reportable
import logging
import multiprocessing as mp
import threading
import deprecation
import traceback

class Logger(Reportable):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.logger_name = 'livenodes'
        self.logger = logging.getLogger(self.logger_name)

    # Only called when a record is actually emitted (see the level checks below), so no caching needed.
    # (A functools.lru_cache(maxsize=1) used to sit here: shared by all instances, it missed on nearly
    # every call once more than one node logged, and it kept the last instance alive.)
    def _construct_str(self):
        limit = 30
        name = str(self)
        if name.startswith('<') and name.endswith('>'):
            # remove the < and > from the string representation
            if hasattr(self, 'name'):
                # if the object has a name attribute, use that
                name = self.name
            elif self.__class__.__name__:
                # otherwise use the class name
                name = self.__class__.__name__
            else:
                name = name[1:-1].split('.')[-1]
        name = name if len(name) < limit else name[:limit - 3] + '...'
        return f"{name: <30}"

    # === Logging Stuff =================
    # Each method checks the level first: building the message (_prep_log) costs far more than the
    # check, and debug() sits on the per-message hot path. Records and reports are the same as before
    # whenever the level is enabled.
    def exception(self, *text):
        if not self.logger.isEnabledFor(logging.ERROR):
            return
        # capture the current call stack
        stack_info = ''.join(traceback.format_stack())
        # log the message along with stack info
        self.logger.exception(self._prep_log(*text), stack_info=stack_info)
        # include the same stack trace in the report
        self._report(
            log=" ".join(str(t) for t in text),
            exc_info=True,
            stack=stack_info
        )

    def error(self, *text):
        if self.logger.isEnabledFor(logging.ERROR):
            self.logger.error(self._prep_log(*text))
            self._report(log=" ".join(str(t) for t in text))

    def warn(self, *text):
        if self.logger.isEnabledFor(logging.WARN):
            self.logger.warning(self._prep_log(*text))
            self._report(log=" ".join(str(t) for t in text))

    def info(self, *text):
        if self.logger.isEnabledFor(logging.INFO):
            self.logger.info(self._prep_log(*text))
            self._report(log=" ".join(str(t) for t in text))

    def debug(self, *text):
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(self._prep_log(*text))
            self._report(log=" ".join(str(t) for t in text))

    @deprecation.deprecated(details="Verbose will be removed, please use debug instead")
    def verbose(self, *text):
        self.debug(*text)

    def _prep_log(self, *text):
        txt = " ".join(str(t) for t in text)
        cur_proc = mp.current_process().name
        cur_thread = threading.current_thread().name
        msg = f"HOST | {cur_proc: <13} | {cur_thread: <13} | {self._construct_str()} | {txt}"
        return msg
    
    def get_logger(self):
        """
        Returns the logger instance for this class.
        This is useful for other components to log messages.
        """
        return self.logger
