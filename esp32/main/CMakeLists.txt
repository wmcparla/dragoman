idf_component_register(SRCS main.c access.c agent.c config.c door.c json_out.c packet.c payload.c radius.c rtl8370.c stp.c tree.c wifi.c
                       REQUIRES esp_driver_gpio esp_http_client esp_netif esp_timer esp_wifi json lwip mbedtls nvs_flash)
