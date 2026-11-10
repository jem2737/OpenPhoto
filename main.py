import image_processor 

a = image_processor.image_loader.load_images("/home/open-photo/Photos")
b = image_processor.image_loader.batcher(a)
print(b)
