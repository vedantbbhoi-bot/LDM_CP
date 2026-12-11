# Curated washer and nut image examples

Place labeled starter images in:

- `pass/` — correctly made washers or nuts that meet the acceptance criteria.
- `fail/` — washers or nuts with a visible defect, such as a bent washer, oval washer hole, damaged nut threads, cracks, chips, deformation, or corrosion.

Use one part per image, in focus, with the same camera distance, orientation, background, and lighting as the live inspection station. Use descriptive filenames that identify the part type and defect for FAIL images. Keep each object type's GOOD references consistent with the part type inspected at the station. Do not mix empty-scene images into either class.

These folders are a curated labeled image library. The dashboard copies Good labels to `pass/` and Defective labels to `fail/`; Empty labels are excluded. When at least four PASS and two FAIL images are present, the server supplies those six labeled images as few-shot examples with each Qwen-VL inspection. This is example-guided inference; Ollama does not change or fine-tune the model weights from these images. The live inspection dataset remains separately organized under `dataset/`.
