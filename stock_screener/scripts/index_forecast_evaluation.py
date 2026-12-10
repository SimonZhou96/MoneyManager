"""Reproducible bootstrap samples and confidence intervals for index evaluations."""
import numpy as np


def block_sample_indices(size, *, block_length=10, draws=4000):
    generator = np.random.default_rng(225)
    starts = generator.integers(0, size, size=(draws, (size + block_length - 1) // block_length))
    return ((starts[:, :, None] + np.arange(block_length)) % size).reshape(draws, -1)[:, :size]


def confidence_interval(samples):
    return [round(float(value), 2) for value in np.quantile(samples, [.025, .975])]
