"""
NFL game model.

Every module in this package is projection code: it may not import market
data, directly or transitively. `tests/test_anti_anchoring.py` discovers this
package automatically and fails if anything here can reach an odds module or
`nfl.market`.
"""
