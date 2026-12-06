"""Compatibility imports for the domain-owned quarterly economy.

New mechanisms belong to histrategy_engine.economy; this module owns no rules.
"""
from histrategy_engine.economy import EconomyParams, QuarterlyEngine, QuarterResult

__all__ = ["EconomyParams", "QuarterResult", "QuarterlyEngine"]
