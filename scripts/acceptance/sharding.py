"""Discover intact unittest suites and assign them to worker processes."""

from collections import Counter
import importlib
from pathlib import Path
import unittest


SUITES = {
    "full": ("test", "test*.py"),
    "extended": ("test/reliability", "stress_*.py"),
}


class DiscoveryLoader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.origins = {}

    def loadTestsFromModule(self, module, *, pattern=None):
        suite = super().loadTestsFromModule(module, pattern=pattern)
        self.origins[id(suite)] = (suite, module)
        return suite


def inventory(suite):
    """Read case IDs and fixture owners while leaving suite execution intact."""
    selectors, fixture_modules = [], set()

    def visit(test):
        if isinstance(test, unittest.BaseTestSuite):
            custom = type(test) is not unittest.TestSuite
            for child in test:
                custom = visit(child) or custom
            return custom
        selector = test.id()
        if not isinstance(selector, str) or not selector:
            raise ValueError("Discovered tests need nonempty string identities.")
        selectors.append(selector)
        fixture_modules.add(type(test).__module__)
        return False

    custom = visit(suite)
    return selectors, sorted(fixture_modules), custom


def describe(root, module, suite):
    selectors, fixture_modules, custom = inventory(suite)
    return {
        "module": module.__name__,
        "origin": Path(module.__file__).resolve().relative_to(root).as_posix(),
        "selectors": selectors,
        "fixture_modules": fixture_modules,
        "custom_suite": custom,
    }


def discover(root, directory, pattern):
    loader = DiscoveryLoader()
    suite = loader.discover(str(root / directory), pattern=pattern, top_level_dir=str(root))
    if loader.errors:
        raise RuntimeError("Unittest discovery failed.\n" + "\n".join(loader.errors))
    if type(suite) is not unittest.TestSuite:
        raise RuntimeError("A custom outer discovery suite cannot be partitioned safely.")
    units = []
    for child in suite:
        if id(child) not in loader.origins:
            raise RuntimeError("Discovery produced a suite without a loadable module origin.")
        _, module = loader.origins[id(child)]
        unit = describe(root, module, child)
        if unit["selectors"] or unit["custom_suite"]:
            units.append(unit)
    selectors = planned_selectors(units)
    duplicates = [selector for selector, count in Counter(selectors).items() if count > 1]
    if duplicates:
        raise ValueError(f"Discovered duplicate test identities: {', '.join(duplicates)}.")
    return units


def planned_selectors(units):
    return [selector for unit in units for selector in unit["selectors"]]


def fixture_groups(units):
    """Keep any shared module fixtures and intervening suites in discovery order."""
    owners = [{unit["module"], *unit["fixture_modules"]} for unit in units]
    last = {module: index for index, modules in enumerate(owners) for module in modules}
    start, end = 0, -1
    for index, modules in enumerate(owners):
        end = max(end, index, *(last[module] for module in modules))
        if index == end:
            yield range(start, end + 1)
            start = end + 1


def partition(units, workers):
    groups = list(fixture_groups(units))
    bins = [[] for _ in range(min(workers, len(groups)))]
    loads = [0] * len(bins)
    weighted = [(sum(len(units[index]["selectors"]) for index in group), group) for group in groups]
    for size, group in sorted(weighted, key=lambda item: -item[0]):
        worker = min(range(len(bins)), key=lambda index: (loads[index], len(bins[index]), index))
        bins[worker].extend(group)
        loads[worker] += size
    return [[units[index] for index in sorted(indices)] for indices in bins]


def load_partition(root, units, pattern):
    loader = unittest.TestLoader()
    # A module's load_tests hook can call discover() relative to this same root.
    loader._top_level_dir = str(root)
    loaded = unittest.TestSuite()
    for unit in units:
        module = importlib.import_module(unit["module"])
        if hasattr(module, "__path__") and hasattr(module, "load_tests"):
            # Use discovery's own package recursion guard for a package hook.
            suites = list(loader.discover(module.__name__, pattern=pattern, top_level_dir=str(root)))
            if len(suites) != 1:
                raise RuntimeError(f"The package returned a different suite: {module.__name__}.")
            suite = suites[0]
        else:
            suite = loader.loadTestsFromModule(module, pattern=pattern)
        if loader.errors:
            raise RuntimeError("Unittest suite loading failed.\n" + "\n".join(loader.errors))
        if describe(root, module, suite) != unit:
            raise RuntimeError(f"The assigned suite changed after discovery: {module.__name__}.")
        loaded.addTest(suite)
    return loaded
