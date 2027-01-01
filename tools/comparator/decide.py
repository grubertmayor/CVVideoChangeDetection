"""What the score of the network does to the motion proof: the rule the program would use, without the program.

A module of alerts.py, nothing to run. Every number of the rule stands here once.
"""
import statistics

SIGHTS, EVERY, MOST_LOOKS, PER_FRAME = (1, 3, 5), 5, 8, 3    # sights of a track that are looked at; looks per track, per frame
LAST = 3                                                     # the median of the last looks counts
LARGE_PCT = 4.0                                              # boxes from this share of the picture on have their own rule
QUIET_S = 10.0                                               # after a start or a relearning the empty scene is not yet empty
NEVER, TWICE, HALF, USUAL = float('inf'), 2.0, 0.5, 1.0      # share of the way that the motion proof asks for


def due(sight):
    return sight in SIGHTS or (sight > max(SIGHTS) and sight % EVERY == 0)


class Decider:
    """Scores of the tracks that have not alerted yet. ``low``: way asked for below the lower threshold, ``high`` above the
    upper one (None: as usual)."""

    def __init__(self, lower, upper=None, low=TWICE, high=None):
        self.lower, self.upper, self.low, self.high = lower, upper, low, high
        self.reset(0.0)

    def reset(self, now):
        """The model starts anew, and with it the numbers of the tracks."""
        self.since, self.sights, self.scores = now, {}, {}

    def looks(self, states, picture, now):
        """The tracks to look at in this frame, new ones first. ``states``: id, box, coasting, confirmed of every track."""
        alive = {state['id'] for state in states}
        for table in (self.sights, self.scores):
            for number in [n for n in table if n not in alive]:
                del table[number]
        wanted = []
        for state in states:
            if state['coasting']:
                continue
            sight = self.sights[state['id']] = self.sights.get(state['id'], 0) + 1
            if (state['confirmed'] or not due(sight) or len(self.scores.get(state['id'], ())) >= MOST_LOOKS
                    or now - self.since < QUIET_S or self.large(state['box'], picture)):
                continue
            wanted.append((sight, state['id'], state))
        return [state for _sight, _number, state in sorted(wanted, key=lambda each: each[:2])[:PER_FRAME]]

    @staticmethod
    def large(box, picture):
        """``picture``: (width, height)"""
        return (box[2] - box[0]) * (box[3] - box[1]) >= LARGE_PCT / 100.0 * picture[0] * picture[1]

    def add(self, number, score):
        self.scores.setdefault(number, []).append(float(score))

    def score(self, number):
        mine = self.scores.get(number)
        return statistics.median(mine[-LAST:]) if mine else None

    def way(self, number, box, picture):
        """How much of the usual way the track has to go before it alerts."""
        score = self.score(number)
        if score is None or self.large(box, picture):
            return USUAL
        if score < self.lower:
            return self.low
        if self.high is not None and self.upper is not None and score >= self.upper:
            return self.high
        return USUAL
