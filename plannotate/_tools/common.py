"""Execution and file helpers shared by external annotation tools."""

import ctypes
import logging
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqRecord import SeqRecord

logger = logging.getLogger(__name__)

# Linux only: prctl lets a child ask to be killed when its parent dies. Elsewhere
# tools simply outlive a killed parent, as before.
_PR_SET_PDEATHSIG = 1
_prctl = ctypes.CDLL(None, use_errno=True).prctl if sys.platform == "linux" else None


def normalize_queries(sequence: "str | Mapping[str, str]") -> dict[str, str]:
    """Resolve a search input to an ordered ``{query_id: sequence}`` mapping.

    A bare string is the single-query case and keeps the historical ``"query"`` id,
    so single-plasmid searches are byte-for-byte unchanged. A mapping is passed
    through as-is, which is how a batch search hands many plasmids to one tool run.
    """
    if isinstance(sequence, str):
        return {"query": sequence}
    return dict(sequence)


def _tool_timeout() -> float | None:
    """Return the seconds an external tool may run, or None for no limit."""
    value = os.environ.get("PLANNOTATE_TOOL_TIMEOUT", "").strip()
    return float(value) if value else None


def _die_with_parent(prctl: Callable[..., int], parent: int) -> None:
    """Have the kernel kill this process when ``parent`` dies.

    NOTE: this runs in the child between fork and exec, while other threads of the
    parent may hold locks, so it must stay minimal: no imports, logging or allocation.
    """
    prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    # the parent may have died before prctl took effect
    if os.getppid() != parent:
        os.kill(os.getpid(), signal.SIGKILL)


def _tool_preexec() -> Callable[[], None] | None:
    """Return what the tool runs before exec, so it does not outlive this process.

    When a gunicorn worker is killed mid-request, its tool would otherwise keep
    running, and using CPU, with nobody waiting for the result.
    """
    if _prctl is None:
        return None
    return partial(_die_with_parent, _prctl, os.getpid())


def run_command(command: str | Sequence[str], tool: str) -> None:
    """Run an external tool and include its diagnostic output in failures.

    ``PLANNOTATE_TOOL_TIMEOUT`` (seconds) bounds each run; unset means no limit.
    """
    arguments = shlex.split(command) if isinstance(command, str) else list(command)
    logger.debug("Executing %s command: %s", tool, shlex.join(arguments))
    timeout = _tool_timeout()
    try:
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=_tool_preexec(),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"{tool} is not installed or available on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        # subprocess.run has already killed the tool, so nothing is left running
        raise RuntimeError(f"{tool} timed out after {timeout:g} seconds") from exc
    if result.returncode != 0:
        diagnostic = result.stderr.strip() or result.stdout.strip() or "no output"
        raise RuntimeError(
            f"{tool} failed with exit code {result.returncode}: {diagnostic}"
        )
    logger.debug("%s command completed successfully", tool)


@contextmanager
def temporary_files(
    sequence: "str | Mapping[str, str]",
) -> Iterator[tuple[str, str]]:
    """Provide temporary FASTA input and tabular output paths.

    ``sequence`` may be a single sequence string or a ``{query_id: sequence}``
    mapping; a mapping is written as a multi-FASTA so one tool invocation searches
    every plasmid at once.
    """
    queries = normalize_queries(sequence)
    records = [SeqRecord(Seq(seq), id=query_id) for query_id, seq in queries.items()]
    with TemporaryDirectory(prefix="plannotate-tool-") as temp_dir:
        query_path = Path(temp_dir) / "query.fasta"
        output_path = Path(temp_dir) / "results.tsv"
        SeqIO.write(records, query_path, "fasta")
        output_path.touch()
        yield str(query_path), str(output_path)


def read_table(
    path: str, columns: str, text_columns: Sequence[str] = ()
) -> pd.DataFrame:
    """Read whitespace-separated output and infer numeric columns.

    ``text_columns`` are exempt from numeric inference. A btop string is the
    motivating case: a gapless, fully identical alignment is reported as a bare
    match run (``"300"``), which would otherwise silently become an integer.
    """
    rows = [line.split() for line in Path(path).read_text().splitlines()]
    dataframe = pd.DataFrame(rows, columns=columns.split())
    exempt = set(text_columns)
    for column in dataframe.columns:
        if column in exempt:
            dataframe[column] = dataframe[column].astype(str)
            continue
        try:
            dataframe[column] = pd.to_numeric(dataframe[column])
        except (TypeError, ValueError):
            pass
    return dataframe
