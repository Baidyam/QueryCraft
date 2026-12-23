-- Olist Brazilian E-Commerce schema
-- Column COMMENTs matter: they are fed to the LLM later as schema context.

CREATE TABLE category_translation (
    product_category_name         TEXT PRIMARY KEY,
    product_category_name_english TEXT NOT NULL
);
COMMENT ON TABLE category_translation IS 'Maps Portuguese product category names to English. A few categories have no translation.';

CREATE TABLE customers (
    customer_id              TEXT PRIMARY KEY,
    customer_unique_id       TEXT NOT NULL,
    customer_zip_code_prefix TEXT,
    customer_city            TEXT,
    customer_state           CHAR(2)
);
COMMENT ON TABLE customers IS 'One row per order-customer. customer_id is generated PER ORDER; use customer_unique_id to identify a real person.';
COMMENT ON COLUMN customers.customer_unique_id IS 'Stable identifier of a real customer. Use this for counting customers or repeat purchases.';
COMMENT ON COLUMN customers.customer_state IS 'Brazilian state code, e.g. SP, RJ, MG.';

CREATE TABLE sellers (
    seller_id              TEXT PRIMARY KEY,
    seller_zip_code_prefix TEXT,
    seller_city            TEXT,
    seller_state           CHAR(2)
);

CREATE TABLE products (
    product_id                 TEXT PRIMARY KEY,
    product_category_name      TEXT,  -- Portuguese; join category_translation for English (no FK: some lack a translation)
    product_name_length        NUMERIC,
    product_description_length NUMERIC,
    product_photos_qty         NUMERIC,
    product_weight_g           NUMERIC,
    product_length_cm          NUMERIC,
    product_height_cm          NUMERIC,
    product_width_cm           NUMERIC
);
COMMENT ON COLUMN products.product_category_name IS 'Category in Portuguese. LEFT JOIN category_translation for English names.';

CREATE TABLE geolocation (
    geolocation_zip_code_prefix TEXT,
    geolocation_lat             DOUBLE PRECISION,
    geolocation_lng             DOUBLE PRECISION,
    geolocation_city            TEXT,
    geolocation_state           CHAR(2)
);
COMMENT ON TABLE geolocation IS 'Many rows per zip prefix (not unique). Aggregate before joining to avoid row multiplication.';

CREATE TABLE orders (
    order_id                      TEXT PRIMARY KEY,
    customer_id                   TEXT NOT NULL REFERENCES customers(customer_id),
    order_status                  TEXT NOT NULL,
    order_purchase_timestamp      TIMESTAMP NOT NULL,
    order_approved_at             TIMESTAMP,
    order_delivered_carrier_date  TIMESTAMP,
    order_delivered_customer_date TIMESTAMP,
    order_estimated_delivery_date TIMESTAMP
);
COMMENT ON COLUMN orders.order_status IS 'One of: delivered, shipped, canceled, unavailable, invoiced, processing, created, approved.';
COMMENT ON COLUMN orders.order_purchase_timestamp IS 'When the order was placed. Use this for time-based analysis of orders and revenue.';
COMMENT ON COLUMN orders.order_estimated_delivery_date IS 'Promised delivery date (time part is always 00:00).';

CREATE TABLE order_items (
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    order_item_id       INTEGER NOT NULL,
    product_id          TEXT NOT NULL REFERENCES products(product_id),
    seller_id           TEXT NOT NULL REFERENCES sellers(seller_id),
    shipping_limit_date TIMESTAMP,
    price               NUMERIC(10,2) NOT NULL,
    freight_value       NUMERIC(10,2) NOT NULL,
    PRIMARY KEY (order_id, order_item_id)
);
COMMENT ON TABLE order_items IS 'One row per item in an order. An order can contain items from several sellers.';
COMMENT ON COLUMN order_items.price IS 'Item price in BRL, excluding freight. Revenue is based on this column.';

CREATE TABLE order_payments (
    order_id             TEXT NOT NULL REFERENCES orders(order_id),
    payment_sequential   INTEGER NOT NULL,
    payment_type         TEXT NOT NULL,
    payment_installments INTEGER,
    payment_value        NUMERIC(10,2) NOT NULL,
    PRIMARY KEY (order_id, payment_sequential)
);
COMMENT ON TABLE order_payments IS 'An order can be paid with several payments (e.g. voucher + credit card).';
COMMENT ON COLUMN order_payments.payment_type IS 'One of: credit_card, boleto, voucher, debit_card, not_defined.';

CREATE TABLE order_reviews (
    review_row_id           BIGSERIAL PRIMARY KEY,  -- surrogate key: review_id is not unique in the raw data
    review_id               TEXT NOT NULL,
    order_id                TEXT NOT NULL REFERENCES orders(order_id),
    review_score            INTEGER NOT NULL CHECK (review_score BETWEEN 1 AND 5),
    review_comment_title    TEXT,
    review_comment_message  TEXT,
    review_creation_date    TIMESTAMP,
    review_answer_timestamp TIMESTAMP
);
COMMENT ON COLUMN order_reviews.review_comment_message IS 'Free-text review in Portuguese, often empty.';

-- Indexes for common join and filter paths
CREATE INDEX idx_orders_customer      ON orders(customer_id);
CREATE INDEX idx_orders_purchase_ts   ON orders(order_purchase_timestamp);
CREATE INDEX idx_orders_status        ON orders(order_status);
CREATE INDEX idx_customers_unique     ON customers(customer_unique_id);
CREATE INDEX idx_items_product        ON order_items(product_id);
CREATE INDEX idx_items_seller         ON order_items(seller_id);
CREATE INDEX idx_reviews_order        ON order_reviews(order_id);
CREATE INDEX idx_products_category    ON products(product_category_name);
CREATE INDEX idx_geolocation_zip      ON geolocation(geolocation_zip_code_prefix);
