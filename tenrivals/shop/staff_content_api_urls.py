from django.urls import path

from . import staff_content_api as api

app_name = 'staff_content_api'

urlpatterns = [
    path('health/', api.health, name='health'),
    path('products/', api.products, name='products'),
    path('products/<int:pk>/', api.product_detail, name='product_detail'),
    path('products/<int:pk>/images/', api.product_images, name='product_images'),
    path('blog/', api.blog_posts, name='blog_posts'),
    path('blog/<int:pk>/', api.blog_detail, name='blog_detail'),
    path('blog/<int:pk>/images/', api.blog_images, name='blog_images'),
    path('collections/', api.collections, name='collections'),
    path('collections/<int:pk>/', api.collection_detail, name='collection_detail'),
    path('collections/<int:pk>/images/', api.collection_images, name='collection_images'),
    path('home-hero/', api.home_hero, name='home_hero'),
]
