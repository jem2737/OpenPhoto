from image_processor import image_loader

a = image_loader.load_images("/home/open-photo/Photos")
b = image_loader.batcher(a,8)
print(b)
