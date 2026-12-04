# Adversarial sampling

Lance Martin, [Automating eval design and hillclimbing with Claude](https://claude.dev/blog/automating-eval-design-and-hillclimbing/), September 28, 2026.

The article argues for choosing evaluation cases whose practical value and difficulty can be described before testing a specific model. Collect issues from real use, then broaden the set to capture difficult inputs that regular usage may underrepresent. For a competition, document what makes each important slice hard and use a separate held-out check before treating local improvements as general gains.
