import asyncio

from sqlalchemy import text

from app.database.connection import engine


async def check_connection():

    try:
        async with engine.connect() as connection:

            result = await connection.execute(
                text("""
                    SELECT
                        current_database(),
                        current_user,
                        version()
                """)
            )

            row = result.one()

            print("Database connection successful!")
            print("Database:", row[0])
            print("User:", row[1])
            print("Version:", row[2])

    except Exception as error:
        print("Database connection failed!")
        print(type(error).__name__, error)
        raise

    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(check_connection())