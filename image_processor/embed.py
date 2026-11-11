import torch
from PIL import Image
from pillow_heif import register_heif_opener
from transformers import AutoModel, AutoProcessor
#takes one batch touple from the batcher. seperate logic needed to break up the entire batch into touples
def embed(img_batch):
    register_heif_opener()
    
    model_name = "google/siglip2-base-patch16-224"
    device = "cuda" if torch.cuda.is_available() else "cpu"
    
    model = AutoModel.from_pretrained(model_name).to(device)
    model.eval()
    processor = AutoProcessor.from_pretrained(model_name)
    images = []
    for image in img_batch:
        images.append(Image.open(img_batch).convert("RGB"))
    
    image_inputs = processor(
    images=images,
    return_tensors="pt"
    ).to(device)

    ## we need to try to do this with GPU batching
    with torch.inference_mode():
        image_features = model.get_image_features(**image_inputs).pooler_output
        image_features = image_features / image_features.norm(dim=-1, keepdim=True)
    
    embed_dict = {}
    for i in range(image_features.shape):
        embed_dict[images[i]]= image_features[i]
    return embed_dict


