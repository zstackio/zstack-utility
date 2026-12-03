# -*- coding: utf-8 -*-
"""Pure helpers for translating KSM policy to a vendor ksmtuned config.

This module deliberately does not execute the configuration as shell input or
perform service/sysfs writes.  Those operations remain in the privileged Agent
under its existing host writer lock and operation journal.
"""

import re

try:
    INTEGER_TYPES = (int, long)  # noqa: F821 (Python 2 Agent runtime)
except NameError:
    INTEGER_TYPES = (int,)


MANAGED_BEGIN = '# BEGIN ZSTACK MEMORY OPTIMIZATION'
MANAGED_END = '# END ZSTACK MEMORY OPTIMIZATION'
# Written in the block when the customer's last line had no line end and the Agent added one.
ADDED_LINE_END = '# ADDED LINE END BEFORE BLOCK'
SLEEP_BASE_KB = 16 * 1024 * 1024


class NativeKsmConfigError(ValueError):
    pass


def parse_memtotal_kb(meminfo):
    """Extract one valid MemTotal value from procfs-compatible text."""
    matches = re.findall(r'(?m)^MemTotal:\s*([0-9]+)\s+kB\s*$', meminfo or '')
    if len(matches) != 1 or int(matches[0]) <= 0:
        raise NativeKsmConfigError('KSM_MEMTOTAL_UNKNOWN')
    return int(matches[0])


def native_sleep_msec(policy_msec, memtotal_kb):
    """Return the smallest native KSM_SLEEP_MSEC which yields at least the requested sysfs value.

    The supported EL8 vendor script calculates
    ``max(10, configured * 16GiB / MemTotal)`` using integer division, which
    below 16 GiB cannot always reach the value exactly; it is then one
    millisecond longer.
    """
    if (isinstance(policy_msec, bool) or not isinstance(policy_msec, INTEGER_TYPES) or
            policy_msec < 10 or isinstance(memtotal_kb, bool) or
            not isinstance(memtotal_kb, INTEGER_TYPES) or memtotal_kb <= 0):
        raise NativeKsmConfigError('KSM_SLEEP_UNREPRESENTABLE')

    # Find the smallest native setting that reaches the desired integer output.
    native = (policy_msec * memtotal_kb + SLEEP_BASE_KB - 1) // SLEEP_BASE_KB
    return max(native, 1)



def _customer_lines(existing_text):
    """Return customer lines with their own line ends, as they were before the managed block was added."""
    # Only "\n" ends a line, as for the shell that sources the file; a CRLF line keeps its "\r".
    lines = re.findall(r'[^\n]*\n|[^\n]+$', existing_text or '')
    if sum(1 for line in lines if line.rstrip('\r\n') == MANAGED_BEGIN) > 1:
        raise NativeKsmConfigError('KSM_CONFIG_MULTIPLE_MANAGED_BLOCKS')
    output = []
    in_managed = False
    before_block = None
    for line in lines:
        text = line.rstrip('\r\n')
        if text == MANAGED_BEGIN:
            if in_managed:
                raise NativeKsmConfigError('KSM_CONFIG_NESTED_MANAGED_BLOCK')
            in_managed = True
            before_block = len(output)
            continue
        if text == MANAGED_END:
            if not in_managed:
                raise NativeKsmConfigError('KSM_CONFIG_UNMATCHED_MANAGED_END')
            in_managed = False
            continue
        if in_managed:
            if text == ADDED_LINE_END and before_block:
                # The Agent ended the customer's last line to start its block; that line end goes again.
                output[before_block - 1] = output[before_block - 1][:-1]
            continue
        output.append(line)
    if in_managed:
        raise NativeKsmConfigError('KSM_CONFIG_UNTERMINATED_MANAGED_BLOCK')
    return output


def remove_config(existing_text):
    """Take the managed block out, leaving the customer content as it was."""
    return ''.join(_customer_lines(existing_text))


def render_config(existing_text, revision, pages_to_scan, native_sleep):
    """Append one managed block, preserving all customer content outside it.

    The block sets fixed min/max and zero boost/decay so the vendor adaptive
    loop becomes a constant-rate scanner.  THRES_COEF=100 prevents its normal
    low-memory stop predicate for nonnegative qemu committed memory.
    """
    if (isinstance(revision, bool) or not isinstance(revision, INTEGER_TYPES) or revision < 1 or
            isinstance(pages_to_scan, bool) or not isinstance(pages_to_scan, INTEGER_TYPES) or
            pages_to_scan < 1 or isinstance(native_sleep, bool) or
            not isinstance(native_sleep, INTEGER_TYPES) or native_sleep < 1):
        raise NativeKsmConfigError('KSM_CONFIG_VALUE_INVALID')

    # ksmtuned sources this file as shell: the appended managed block wins over
    # earlier customer assignments without rewriting them.
    output = _customer_lines(existing_text)
    added_line_end = bool(output) and not output[-1].endswith('\n')
    if added_line_end:
        output[-1] += '\n'

    # The vendor script sources this file; values are validated decimal
    # literals and operation identity is intentionally not interpolated.
    block = [
        MANAGED_BEGIN,
        '# CONFIG_REVISION=%d' % revision,
        'KSM_NPAGES_MIN=%d' % pages_to_scan,
        'KSM_NPAGES_MAX=%d' % pages_to_scan,
        'KSM_NPAGES_BOOST=0',
        'KSM_NPAGES_DECAY=0',
        'KSM_SLEEP_MSEC=%d' % native_sleep,
        'KSM_THRES_COEF=100',
        'KSM_THRES_CONST=2048',
        MANAGED_END,
    ]
    if added_line_end:
        block.insert(1, ADDED_LINE_END)
    return ''.join(output) + '\n'.join(block) + '\n'
