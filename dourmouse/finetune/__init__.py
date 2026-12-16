"""Fine-tuning pipeline: masked step traces, dataset builder, MLX LoRA training, promotion gate.

The pipeline lets a small local model learn to drive the OnePlus phone and the browser the way the cloud model
does today. Nothing here trains on raw message text: every step is masked when it is written (see ``masking``).
The router keeps using the cloud model until ``evalgate`` promotes a trained adapter.
"""
