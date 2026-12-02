'''

@author: frank
'''
import logging
import sys
import os.path
import gzip
import shutil
import threading
import pprint
import traceback

import simplejson
from .concurrentlog_handler import ConcurrentRotatingFileHandler
from random import randint

class ZstackLoggingContext(object):
    def __init__(self):
        self.tl = threading.local()

    def set_task_uuid(self, uuid):
        self.tl.task_uuid = uuid

    def get_task_uuid(self):
        try:
            return self.tl.task_uuid
        except AttributeError:
            return None

_zstack_logging_context = ZstackLoggingContext()

def set_task_uuid(task_uuid):
    _zstack_logging_context.set_task_uuid(task_uuid)

def get_task_uuid():
    return _zstack_logging_context.get_task_uuid()

class TaskUuidFilter(logging.Filter):
    def filter(self, record):
        uuid = get_task_uuid()
        if uuid:
            record.task_uuid = uuid
        else:
            record.task_uuid = 'None'
        return True

class ZstackRotatingFileHandler(ConcurrentRotatingFileHandler):
    def __init__(self, filename, **kws):
        super(ZstackRotatingFileHandler, self).__init__(filename, **kws)
        backupCount = kws.get('backupCount', 0)
        self.backup_count = backupCount

    def doArchive(self, old_log):
        try:
            with open(old_log, 'rb') as log:
                with gzip.open(old_log + '.gz', 'wb') as comp_log:
                    shutil.copyfileobj(log, comp_log)
        except:
            pass
        finally:
            os.remove(old_log)

    def doRollover(self):
        """
        Do a rollover, as described in __init__().
        """
        self._close()
        if self.backupCount <= 0:
            # Don't keep any backups, just overwrite the existing backup file
            # Locking doesn't much matter here; since we are overwriting it anyway
            self.stream = self._open("w")
            return
        try:
            # Determine if we can rename the log file or not. Windows refuses to
            # rename an open file, Unix is inode base so it doesn't care.

            # Attempt to rename logfile to tempname:  There is a slight race-condition here, but it seems unavoidable
            tmpname = None
            while not tmpname or os.path.exists(tmpname):
                tmpname = "%s.rotate.%08d" % (self.baseFilename, randint(0, 99999999))
            try:
                # Do a rename test to determine if we can successfully rename the log file
                os.rename(self.baseFilename, tmpname)
            except (IOError, OSError):
                exc_value = sys.exc_info()[1]
                self._degrade(True, "rename failed.  File in use?  "
                                    "exception=%s", exc_value)
                return

            # Q: Is there some way to protect this code from a KeboardInterupt?
            # This isn't necessarily a data loss issue, but it certainly does
            # break the rotation process during stress testing.

            # There is currently no mechanism in place to handle the situation
            # where one of these log files cannot be renamed. (Example, user
            # opens "logfile.3" in notepad); we could test rename each file, but
            # nobody's complained about this being an issue; so the additional
            # code complexity isn't warranted.
            for i in range(self.backupCount - 1, 0, -1):
                sfn = "%s.%d.gz" % (self.baseFilename, i)
                dfn = "%s.%d.gz" % (self.baseFilename, i + 1)
                if os.path.exists(sfn):
                    # print "%s -> %s" % (sfn, dfn)
                    if os.path.exists(dfn):
                        os.remove(dfn)
                    os.rename(sfn, dfn)
            dfn = self.baseFilename + ".1"
            if os.path.exists(dfn):
                os.remove(dfn)
            os.rename(tmpname, dfn)
            self.doArchive(dfn)
            # print "%s -> %s" % (self.baseFilename, dfn)
            self._degrade(False, "Rotation completed")
        finally:
            # Re-open the output stream, but if "delay" is enabled then wait
            # until the next emit() call. This could reduce rename contention in
            # some usage patterns.
            if not self.delay:
                self.stream = self._open()

class LogConfig(object):
    instance = None

    LOG_FOLER = '/var/log/zstack'
    LOG_FORMAT = '%(asctime)s %(thread)d [task=%(task_uuid)s] %(levelname)s [%(name)s] %(message)s'

    def __init__(self):
        if not os.path.exists(self.LOG_FOLER):
            os.makedirs(self.LOG_FOLER, 0o755)
        self.log_path = os.path.join(self.LOG_FOLER, 'zstack.log')
        self.log_level = logging.DEBUG
        self.log_to_console = True
        self.log_format = self.LOG_FORMAT

    def set_log_to_console(self, to_console):
        self.log_to_console = to_console

    def get_log_path(self):
        return self.log_path

    def set_log_path(self, path):
        self.log_path = path

    def set_log_level(self, level):
        self.log_level = level

    def configure(self):
        dirname = os.path.dirname(self.log_path)
        if not os.path.exists(dirname):
            os.makedirs(dirname, 0o755)

    def get_logger(self, name, logfd=None):
        logger = logging.getLogger(name)
        if len(logger.handlers) > 0:
            return logger

        logger.setLevel(logging.DEBUG)
        logger.addFilter(TaskUuidFilter())
        max_rotate_handler = ZstackRotatingFileHandler(self.log_path, maxBytes=30*1024*1024, backupCount=30)
        formatter = logging.Formatter(self.LOG_FORMAT)
        max_rotate_handler.setFormatter(formatter)
        max_rotate_handler.setLevel(logging.DEBUG)
        logger.addHandler(max_rotate_handler)
        if self.log_to_console:
            if not logfd:
                logfd = sys.stdout
            ch = logging.StreamHandler(logfd)
            ch.setLevel(logging.DEBUG)
            ch.setFormatter(formatter)
            logger.addHandler(ch)
        return logger

    @staticmethod
    def get_log_config():
        if not LogConfig.instance:
            LogConfig.instance = LogConfig()
        return LogConfig.instance

def get_logfile_path():
    return LogConfig.get_log_config().get_log_path()

def set_logfile_path(path):
    LogConfig.get_log_config().set_log_path(path)

def configure_log(log_path, level=logging.DEBUG, log_to_console=False):
    cfg = LogConfig.get_log_config()
    log_dir = os.path.dirname(log_path)
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)
    cfg.set_log_path(log_path)
    cfg.set_log_level(level)
    cfg.set_log_to_console(log_to_console)
    cfg.configure()

def get_logger(name, logfd=None):
    return LogConfig.get_log_config().get_logger(name, logfd)

def cleanup_log(hostname, username, password, port = 22):
    from . import ssh
    ssh.execute('''cd /var/log/zstack; tar --ignore-failed-read -zcf zstack-logs-`date +%y%m%d-%H%M%S`.tgz *.log.* *.log; find . -name "*.log"|while read file; do echo "" > $file; done''', hostname, username, password, port=port)

def cleanup_local_log():
    from . import shell
    shell.call('''cd /var/log/zstack; tar --ignore-failed-read -zcf zstack-logs-`date +%y%m%d-%H%M%S`.tgz *.log.* *.log; find . -name "*.log"|while read file; do echo "" > $file; done''')


SENSITIVE_FIELD_NAME = 'SENSITIVE_FIELDS'
SENSITIVE_JSON_FIELD_NAMES = frozenset(('encryptedDek',))
SENSITIVE_REQUEST_OMITTED = '[sensitive request omitted]'

def sensitive_fields(*paths, **typed_paths):
    """
        paths must be a path like "password" or "vmInfo.password"
    """
    def ret(old_init):
        def __init__(self, *args, **kwargs):
            if paths:
                ps = ["obj['" + p.replace(".", "']['") + "']" for p in paths]
                setattr(self, SENSITIVE_FIELD_NAME, ps)
            old_init(self)
        return __init__
    return ret


def _mask_sensitive_json_fields(value):
    masked = False
    if isinstance(value, dict):
        for key, child in value.items():
            if key in SENSITIVE_JSON_FIELD_NAMES:
                value[key] = '*****'
                masked = True
            elif _mask_sensitive_json_fields(child):
                masked = True
    elif isinstance(value, list):
        for child in value:
            if _mask_sensitive_json_fields(child):
                masked = True
    return masked


def redact_request_body(cmd, cmd_str):
    if not cmd_str:
        return cmd_str, False

    declared = bool(cmd) and hasattr(cmd, SENSITIVE_FIELD_NAME)
    field_paths = getattr(cmd, SENSITIVE_FIELD_NAME, ()) if declared else ()
    try:
        obj = simplejson.loads(cmd_str)
        masked = _mask_sensitive_json_fields(obj)
    except (ValueError, TypeError, RecursionError):
        return SENSITIVE_REQUEST_OMITTED, True

    if isinstance(obj, dict):
        if SENSITIVE_FIELD_NAME in obj and not field_paths:
            return SENSITIVE_REQUEST_OMITTED, True
        for path in field_paths:
            try:
                exec(("if {0}: {0}='*****'".format(path)), {'obj': obj})
            except:
                pass
        if SENSITIVE_FIELD_NAME in obj:
            del obj[SENSITIVE_FIELD_NAME]
    elif declared and not masked:
        return '<non-object body with sensitive fields omitted>', True

    if not masked and not declared:
        return cmd_str, False
    return simplejson.dumps(obj), bool(masked or field_paths)


def mask_sensitive_field(cmd, cmd_str):
    # type:(object, str) -> str
    return redact_request_body(cmd, cmd_str)[0]


def format_exception_for_log(error, args, kwargs, request_body_key):
    requests = [arg for arg in args if isinstance(arg, dict)]
    requests.extend(arg for arg in kwargs.values() if isinstance(arg, dict))
    sensitive = any(redact_request_body(None, arg[request_body_key])[1]
                    for arg in requests if request_body_key in arg)
    if sensitive:
        frames = traceback.extract_tb(error.__traceback__)
        stack = '\n'.join('%s:%s in %s' % (frame.filename, frame.lineno, frame.name)
                          for frame in frames)
        return '%s\n%s\nargs:%s' % (type(error).__name__, stack, SENSITIVE_REQUEST_OMITTED)
    return '%s\n%s\nargs:%s' % (str(error),
                               ''.join(traceback.format_exception(type(error), error, error.__traceback__)),
                               pprint.pformat([args, kwargs]))
