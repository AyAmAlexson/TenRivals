"""Fixed shop-home category tiles. Staff can replace each photo."""

HOME_CATEGORY_SPECS = (
    {
        'code': 'rackets',
        'label': 'Rackets',
        'lead': 'Frames we string and play.',
        'fallback': 'assets/img/home-cats/rackets.jpg',
        'stock_type': 'RACKET',
        'catalog': None,
    },
    {
        'code': 'shoes',
        'label': 'Shoes',
        'lead': 'Clay, hard court, and a full season.',
        'fallback': 'assets/img/home-cats/shoes.jpg',
        'stock_type': 'M_SHOES',
        'catalog': None,
    },
    {
        'code': 'bags',
        'label': 'Bags',
        'lead': 'Built for a real session.',
        'fallback': 'assets/img/home-cats/bags.jpg',
        'stock_type': 'BAGS',
        'catalog': None,
    },
    {
        'code': 'clothing',
        'label': 'Clothing',
        'lead': 'Shirts, shorts, and match-day layers.',
        'fallback': 'assets/img/home-cats/clothing.jpg',
        'stock_type': 'M_APP',
        'catalog': None,
    },
    {
        'code': 'balls',
        'label': 'Balls',
        'lead': 'Practice, match, and machine cans.',
        'fallback': 'assets/img/home-cats/balls.jpg',
        'stock_type': None,
        'catalog': 'balls',
    },
    {
        'code': 'accessories',
        'label': 'Accessories',
        'lead': 'Grips and the small things that change feel.',
        'fallback': 'assets/img/home-cats/accessories.jpg',
        'stock_type': 'ACC_GEAR',
        'catalog': None,
    },
)

HOME_CATEGORY_CODES = {row['code'] for row in HOME_CATEGORY_SPECS}
