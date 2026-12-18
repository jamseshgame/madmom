"""Engine modules. Importing this package registers every engine into
the global registry via side effect."""
from __future__ import annotations

from . import grid_librosa, grid_manual, onsets_librosa  # noqa: F401

# Beat-anchored grid engines (see ../beat_grid.py). madmom and librosa are
# imported lazily inside the runners, so registration never fails here.
from . import grid_librosa_anchored, grid_madmom  # noqa: F401

try:
    from . import grid_allinone  # noqa: F401
except ImportError:
    # all-in-one is an extras dep — skip when not installed
    pass

try:
    from . import onsets_basic_pitch, pitches_basic_pitch  # noqa: F401
except ImportError:
    # basic-pitch is an extras dep — skip when not installed
    pass

try:
    from . import onsets_aubio  # noqa: F401
except ImportError:
    # aubio is an extras dep — skip when not installed
    pass

from . import pitches_passthrough  # noqa: F401

from . import pitches_yin  # noqa: F401

from . import pitches_centroid  # noqa: F401

try:
    from . import pitches_crepe  # noqa: F401
except ImportError:
    # torchcrepe is an extras dep — skip when not installed
    pass

from . import quantized_engines  # noqa: F401

from . import lanes_engines  # noqa: F401

from . import playability_engines  # noqa: F401

from . import difficulty_engines  # noqa: F401

# Drum column (numpy/scipy only): drum-bandsplit / drum-class / drum-gm /
# drum-class-removal.
from . import drums_engines  # noqa: F401

# Pretrained drum transcription (adtof-pytorch). Registers even when the
# package is absent (the runner raises with the install command) so the
# catalog shows it exists.
from . import onsets_adtof  # noqa: F401

# Pitched-instrument V3 engines: contour-dp lanes, phrase-consistency filter,
# importance-score difficulty.
from . import difficulty_importance, lanes_contour, phrase_consistency  # noqa: F401

# One-shot guitar column: madmom CNN onsets gated on the beat grid,
# harmonic-cluster pitches, guitar-lanes, guitar-reduction difficulties.
# madmom / librosa / scipy are imported lazily inside the runners.
from . import difficulty_guitar, lanes_guitar, onsets_madmom, pitches_harmonic  # noqa: F401
