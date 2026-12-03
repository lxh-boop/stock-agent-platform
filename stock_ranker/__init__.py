"""Cross-sectional stock ranking research models."""

from .registered_ensemble import RankerMember, RegisteredRankEnsemble

__all__ = ["MasterRanker", "RankerMember", "RegisteredRankEnsemble"]


def __getattr__(name):
    if name == "MasterRanker":
        # Only the research model needs PyTorch. The daily ranker uses LightGBM.
        from .master import MasterRanker

        return MasterRanker
    raise AttributeError(name)
