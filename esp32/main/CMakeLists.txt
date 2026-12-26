idf_component_register(SRCS main.c agent.c config.c json_out.c packet.c payload.c rtl8370.c stp.c tree.c wifi.c
                       REQUIRES esp_driver_gpio esp_http_client esp_netif esp_timer esp_wifi json mbedtls nvs_flash)
