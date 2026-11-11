from image_processor import image_loader

# a = image_loader.load_images("/home/open-photo/Photos")
# b = image_loader.batcher(a,8)
# print(b)

c = image_loader.get_google_metadata("/home/open-photo/Photos/google_photos/Takeout/Google Photos/Photos from 2023/IMG_2920.PNG")
print(c)
