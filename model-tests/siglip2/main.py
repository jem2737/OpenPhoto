import torch
from PIL import Image
from pillow_heif import register_heif_opener
from transformers import AutoModel, AutoProcessor

register_heif_opener()

model_name = "google/siglip2-base-patch16-224"

device = "cuda" if torch.cuda.is_available() else "cpu"
#device = "cuda" 

model = AutoModel.from_pretrained(model_name).to(device)
model.eval()

processor = AutoProcessor.from_pretrained(model_name)

#image = Image.open("IMG_5362.HEIC").convert("RGB")
image = Image.open("IMG_1671.heic").convert("RGB")

queries = [
    "dog",
    "cat",
    "person in a boat",
    "umbrella",
    "person",
]

image_inputs = processor(
    images=image,
    return_tensors="pt"
).to(device)

text_inputs = processor(
    text=queries,
    padding="max_length",
    max_length=64,
    return_tensors="pt"
).to(device)

with torch.inference_mode():
    image_features = model.get_image_features(**image_inputs).pooler_output
    text_features = model.get_text_features(**text_inputs).pooler_output

    image_features = image_features / image_features.norm(dim=-1, keepdim=True)
    text_features = text_features / text_features.norm(dim=-1, keepdim=True)

    similarities = image_features @ text_features.T

for query, score in zip(queries, similarities[0].tolist()):
    print(f"{query}: {score:.4f}")

print("Image embedding shape:", image_features.shape)

