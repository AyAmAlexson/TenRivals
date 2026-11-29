"""Fixed shop-home category tiles. Staff can replace each photo."""

HOME_CATEGORY_SPECS = (
    {
        'code': 'rackets',
        'label': 'Rackets',
        'fallback': 'assets/img/home-cats/rackets.jpg',
        'stock_type': 'RACKET',
        'catalog': None,
    },
    {
        'code': 'shoes',
        'label': 'Shoes',
        'fallback': 'assets/img/home-cats/shoes.jpg',
        'stock_type': 'M_SHOES',
        'catalog': None,
    },
    {
        'code': 'bags',
        'label': 'Bags',
        'fallback': 'assets/img/home-cats/bags.jpg',
        'stock_type': 'BAGS',
        'catalog': None,
    },
    {
        'code': 'clothing',
        'label': 'Clothing',
        'fallback': 'assets/img/home-cats/clothing.jpg',
        'stock_type': 'M_APP',
        'catalog': None,
    },
    {
        'code': 'balls',
        'label': 'Balls',
        'fallback': 'assets/img/home-cats/balls.jpg',
        'stock_type': None,
        'catalog': 'balls',
    },
    {
        'code': 'accessories',
        'label': 'Accessories',
        'fallback': 'assets/img/home-cats/accessories.jpg',
        'stock_type': 'ACC_GEAR',
        'catalog': None,
    },
)

HOME_CATEGORY_CODES = {row['code'] for row in HOME_CATEGORY_SPECS}
