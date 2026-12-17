"""Keyword baseline for classifying arXiv abstracts into one of six categories."""

KEYWORDS = {
    "cs.AI": ["agent", "planning", "reasoning", "reinforcement", "decision"],
    "cs.CL": ["language", "text", "linguistic", "translation", "token"],
    "cs.CV": ["image", "visual", "video", "pixel", "segmentation"],
    "math.PR": ["probability", "random", "stochastic", "theorem", "martingale"],
    "q-bio.NC": ["neuron", "neural activity", "brain", "cortex", "cognitive"],
    "astro-ph.GA": ["galaxy", "galaxies", "stellar", "star formation", "halo"],
}


def solution(abstracts):
    """
    Args:
        abstracts: list of abstract strings
    Returns:
        list of predicted labels, one per abstract, each one of the six categories
    """
    predictions = []
    for text in abstracts:
        lower = text.lower()
        scores = {label: sum(lower.count(w) for w in words) for label, words in KEYWORDS.items()}
        predictions.append(max(scores, key=scores.get))
    return predictions
